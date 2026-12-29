# 录音转文字 MVP 交接文档

## 1. 项目目的与使用场景

个人在 Mac 上运行服务，通过浏览器或同一可信局域网内的 iPhone 打开页面，上传语音备忘录等音频，获得可编辑、复制和导出的文字。音频会发送至 DeepSeek ASR。项目目前没有登录功能，不应直接暴露到公网。

## 2. 功能状态

### 已实现

- 页面选择音频，显示文件名和大小，上传后显示阶段、用时、分段进度和已识别文字。
- 后端接收 multipart 文件，限制 500 MiB，使用 FFmpeg 转为 16 kHz、单声道、16 位 PCM WAV，并按 110 秒切片。
- 逐片请求 DeepSeek，按顺序合并结果。对部分 HTTP 错误、传输错误和无效响应最多尝试 5 次，重试间隔为 1、2、4、8 秒。
- 任务结束后清理临时音频。结果和任务状态保存在进程内，完成后保留约一小时，后续请求触发过期清理。
- 任务结束后可编辑、复制和导出 TXT。浏览器通过 client_task_id 避免同一进程内重复创建已登记的任务。

### 半成品与限制

- 上传和状态恢复依赖浏览器持续运行。刷新页面无法自动找回任务，服务重启会丢失内存中的任务与结果。
- 复制依赖浏览器剪贴板权限，失败时页面提示手动复制。
- 尚无历史记录、持久化、说话人区分或身份认证。切片边界可能截断词句。
- 真实 ASR 端到端成功状态未知。此前对话提到有 API 用量，但没有可靠的完整成功记录。健康检查不会调用 ASR。

### 已知问题与风险

- 曾多次出现“上传连接暂时中断，正在确认任务状态…”。前次检查发现 Mac 的 8000 端口没有监听。页面在 fetch 抛出 TypeError 时每秒重新 POST 同一文件，提示文字容易让人误以为正在查询任务状态，且没有重试上限。
- client_task_id 去重仅在当前服务进程内有效。服务重启后无法找回旧任务。若之前的识别已产生用量，重传可能重复计费。请求超时也可能发生在供应商处理完成之后。
- 上传完成前没有独立任务状态查询接口。重复 POST 仍需经过请求体解析，可能消耗带宽。
- 任务失败后没有从失败片段继续的入口。页面再次开始会创建新任务，可能重发已成功片段。
- FFmpeg 转换在线程中执行，进程异常退出时的临时文件清理行为未知。

## 3. 技术栈与运行

- Python 3.10 以上，FastAPI、Uvicorn、httpx、python-multipart、python-dotenv。
- 前端为 index.html 内的 HTML、CSS 和原生 JavaScript，由 FastAPI 提供。没有独立 Next.js 服务。
- FFmpeg 命令行转换。依赖范围见 requirements.txt。

在项目根目录运行。已有虚拟环境时可以直接激活，首次配置可执行以下命令。

~~~bash
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements.txt
~~~

确保 FFmpeg 已安装。按 .env.example 配置本地 .env，密钥只保留在后端。已有 .env 时不要覆盖。

~~~bash
source .venv/bin/activate
ffmpeg -version
python -m uvicorn app:app --host 127.0.0.1 --port 8000
~~~

Mac 打开 http://127.0.0.1:8000 。需要 iPhone 同网访问时，可在可信局域网使用 --host 0.0.0.0，并通过 ipconfig getifaddr en0 获取适用的地址。该模式没有登录保护。网络接口和地址可能变化。

### 检查命令

~~~bash
curl -fsS http://127.0.0.1:8000/health
curl -sS -o /dev/null -w 'HTTP %{http_code}\n' http://127.0.0.1:8000/
ffmpeg -version
ffprobe -version
~~~

未发现自动化测试文件或测试命令。以上为本地冒烟检查，不会调用付费 ASR。手动端到端验证需选短录音上传，可能产生费用。

## 4. 架构与关键文件

浏览器访问 GET /，上传 POST /api/transcribe。后端保存临时文件并创建异步任务，返回 job_id。浏览器轮询 GET /api/transcribe/{job_id}，直到完成或失败。

- app.py：路由、上传限制、临时文件、FFmpeg 转换、异步识别、重试、内存任务状态和健康检查。
- index.html：页面、上传、轮询、进度展示、文字编辑和导出。
- requirements.txt：Python 依赖范围。
- README.md：初始运行说明、限制与隐私说明。
- .env.example：环境变量配置示例。实际 .env 含凭据，交接时不要提交或复制其内容。

## 5. 数据格式与外部接口

- POST /api/transcribe 接收 multipart/form-data，字段为 file 和 client_task_id，返回 job_id、filename。
- 状态接口返回 status、phase、total_chunks、succeeded_chunks、failed_chunks、retry_count、current_chunk、current_attempt、elapsed_seconds、text、error 等字段，以及 job_id、filename。
- status 为 processing、completed 或 failed。phase 包括 converting、recognizing、retrying、completed、failed。
- GET /health 返回 status 和 api_key_configured，后者仅表示配置非空。
- 外部接口为 POST https://api.deepseek.com/v1/tools/asr，使用 Bearer 认证和 multipart 的 file 字段，预期 JSON 包含字符串 text。
- 环境变量名为 DEEPSEEK_API_KEY 和可选的 FFMPEG_PATH。前端不应接触密钥。
- 代码按 8 MiB 上限检查切片。外部接口当前规则和计费需在需要时核对官方文档。

## 6. 设计决策

- 单体服务直接提供静态页面，减少个人本地使用的启动步骤。
- 110 秒切片为项目采用的保守时长，便于处理长录音并控制单次请求大小。
- 逐片处理和重试保留已成功片段，减少重复请求。传输异常后是否已计费无法由客户端确定。
- 使用内存存储和临时目录简化部署与音频清理，代价是重启后无法恢复任务。
- client_task_id 用于同一进程内去重，避免响应丢失后重复创建已登记的任务。

## 7. 运行记录与踩坑

- 曾尝试按独立 Next.js 前端启动的思路排查，实际项目只有 FastAPI 提供的 HTML 页面。
- 曾出现页面打开后上传提示持续不变，检查发现后端未监听 8000。恢复服务后健康接口返回 ok，首页返回 HTTP 200。服务为何退出未知。
- 此前普通命令环境禁止绑定端口或无法访问主机监听，需在 Mac 本机权限下确认服务状态。
- 仅检查健康接口不能证明 FFmpeg 转换或真实 ASR 成功。此前提到的本地切片测试不能替代端到端识别验证。
- 服务通过工具启动的进程能否长期存活未知。每次使用前可先检查健康接口。

## 8. TODO 与建议下一步

1. 优先确认当前服务存活，并用用户授权的短录音验证一次完整流程。记录阶段和错误，避免记录密钥及录音内容。
2. 为上传重试增加明确的停止条件和取消入口，改进提示。考虑按 client_task_id 查询状态，减少重复上传。
3. 设计任务持久化与断点续转，明确音频和文字的保留策略，再实现失败片段续转。
4. 增加不调用真实 ASR 的自动化测试，覆盖上传校验、去重、重试、状态变化和过期清理。
5. 如需长期运行，评估适合 Mac 的进程管理方式。若扩大访问范围，先设计认证和访问控制。
