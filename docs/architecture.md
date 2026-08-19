# 架构说明

## 组件

```text
MCP Host
   │ stdio
   ▼
FastMCP Gateway
   ├── Settings / path policy
   ├── public capture sessions
   ├── pagination and result limits
   └── ReplayBackend contract
            │ authenticated local file-spool JSON
            ▼
      qrenderdoc Python extension
            ├── CaptureContext / UI thread
            ├── ReplayController / replay thread
            └── one active capture
```

Gateway 使用现代 Python 和稳定版 MCP SDK。扩展运行在 qrenderdoc 1.44 自带的 Python
3.6 中，直接使用与当前 RenderDoc 完全匹配的 `qrenderdoc`/`renderdoc` 模块。进程隔离后，
升级 MCP SDK 不会迫使 RenderDoc 内嵌 Python 一同升级，RenderDoc 崩溃也不会直接破坏
MCP stdio 协议进程。

## 状态所有权

- Gateway 生成公开的 `capture_id`。
- Bridge 生成私有 handle，永远不返回给 MCP 客户端。
- qrenderdoc UI 拥有 capture 和 `ReplayController`，因此真实后端最多保留一个 MCP 会话。
- Gateway 的会话锁和 Bridge 的全局请求锁共同保证 Replay 请求串行执行。
- 工具显式接收 `capture_id` 和 `event_id`；检查事件时扩展会明确调用 `SetEventID` 和
  `ReplayController.SetFrameEvent`，不会暗中沿用此前选择。

## 后端契约

`ReplayBackend` 当前定义以下操作：

```text
health
launch_program
open_capture / close_capture
list_actions
get_event
inspect_event
get_pipeline_state
get_shader
get_vertex_data
list_constant_buffers
get_constant_buffer
```

后续增加 Texture、通用 Buffer、Pixel History 时，应先扩展领域模型和后端契约，
再注册 MCP 工具。MCP handler 不得直接 import `renderdoc`。

## Bridge RPC

Gateway 到扩展使用一请求/响应各一个 JSON 文件的本地队列。每个请求都携带安装脚本生成
的随机令牌，每个响应必须复用请求 ID。请求和响应先写临时文件再原子改名，避免读取半写入
内容；随机令牌不进入文件名或日志。

```json
{"id":"req_1","method":"open_capture","params":{"path":"C:\\captures\\frame.rdc"}}
{"id":"req_1","ok":true,"result":{"handle":"worker_1","api":"D3D12","frame_number":0}}
```

错误响应：

```json
{
  "id": "req_2",
  "ok": false,
  "error": {
    "code": "REPLAY_FAILED",
    "message": "Capture could not be replayed",
    "renderdoc_code": "APIUnsupported"
  }
}
```

Bridge 使用项目内被 Git 忽略的隐藏文件队列返回响应，不占用 MCP stdio，也不依赖
qrenderdoc 精简 Python 中缺失的 `_socket` 模块。队列目录必须同时对 Codex MCP 进程和
qrenderdoc 可写；Gateway 对响应和 Capture 加载设置超时，并把 Bridge 错误归一化为 MCP
错误结构。

## 线程边界

- `CaptureContext`、窗口状态和 Capture Viewer 回调只在 UI 线程访问；来自队列线程的调用
  通过 `MiniQtHelper.InvokeOntoUIThread` 同步转发。
- `ReplayController` 只在 RenderDoc replay 线程访问；检查事件通过
  `ReplayManager.BlockInvoke` 执行。
- Bridge 每次只处理一个领域请求，避免 UI 选择状态与 replay 状态交错。
- 程序启动由 Bridge 调用 `ReplayManager.ExecuteAndInject`，Gateway 先校验独立的可执行文件
  根目录白名单并把参数数组编码为 Windows 命令行；不经过 shell，也不允许修改环境变量。

## 数据限制

- Action、usage 和 message 列表必须分页。
- Texture 默认返回 metadata/thumbnail；完整内容写 artifact。
- 顶点记录按 instance × draw vertex 使用 cursor/limit 分页；每条 attribute 同时返回解码值和
  原始十六进制字节，无法解码的特殊格式仍可无损访问。
- 常量缓冲按 stage/block/array 分组；变量树完整返回，原始字节使用 offset/length 分页并受
  全局单页硬上限约束。
- Shader 源码、反汇编和原始字节使用 cursor 分页；reflection 不内联源码或 raw bytes，避免
  单次响应越界。
- Pipeline 的通用快照直接返回；API 专有状态先发现顶层 section，再逐 section 读取。
- API 专有字段放入 `api_specific`，常用字段使用跨 API 的归一化模型。

## 真实 Replay 生命周期

扩展使用 `CaptureContext.LoadCapture` 打开文件，并通过 `CaptureViewer` 的 loaded/closed
回调确认异步状态变化。关闭 capture 由 `CaptureContext.CloseCapture` 完成；扩展卸载时先
停止本机监听线程，再注销 Capture Viewer。qrenderdoc 本身负责 Replay API 与
`ReplayController` 的创建和销毁。
