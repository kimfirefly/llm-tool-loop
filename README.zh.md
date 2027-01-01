# llm-tool-loop

一个可导入、纯 Python 标准库实现的 **OpenAI 兼容聊天客户端与工具调用循环**。支持 `/chat/completions` 接口、在指定工作区沙箱内执行受控工具，并以库或命令行（CLI）方式返回结果。

- 运行时与测试均**零第三方依赖**。
- API 密钥**只从环境变量读取**（库调用也可显式传入内存字符串，但包本身绝不读取密钥文件）；密钥不写入磁盘，也不提供命令行密钥参数。
- 默认开启只读文件工具；覆盖写文件工具与 Python 子进程工具默认关闭，必须显式用 `--enable-*` 参数开启。
- 所有文件工具路径统一相对工作区根目录解析，采用组件级包含关系判断、符号链接解析与反斜杠归一化。

## 环境要求

- Python **3.10+**（CI 模板矩阵：3.10、3.11、3.12、3.13）。
- 无需安装第三方包；在仓库根目录直接运行，或把根目录加入 `PYTHONPATH`。

## 目录结构

- `llm_tool_loop/core.py` —— HTTP 客户端、工具注册表、沙箱、异常类型与 CLI 参数解析。
- `llm_tool_loop/__init__.py` —— 对外导出的库接口。
- `llm_tool_loop/__main__.py` —— 支持 `python -m llm_tool_loop` 与脚本直跑。
- `tests/` —— 离线测试，使用绑定在 `127.0.0.1` 随机端口（端口 `0`）的本地 `ThreadingHTTPServer` 模拟上游。
- `ci/test.yml` —— GitHub Actions 工作流模板。

## 配置说明

### 环境变量

| 环境变量 | 用途 | 优先级 / 默认值 |
| --- | --- | --- |
| `LLM_API_KEY` | API 密钥 | CLI 读取密钥的首选变量 |
| `DEEPSEEK_API_KEY` | API 密钥备选 | 当 `LLM_API_KEY` 未设置或为空白时使用 |
| `DEEPSEEK_KEY` | 旧版兼容密钥变量 | 当上述两个变量都为空时使用 |
| `LLM_BASE_URL` | 接口 Base URL | 环境变量首选 |
| `OPENAI_BASE_URL` | 接口 Base URL 备选 | 当 `LLM_BASE_URL` 为空时使用 |
| `LLM_MODEL` | 模型名称 | 环境变量覆盖模型 |

优先级规则：

- **Base URL**：`--base-url`（别名 `--base`） > `LLM_BASE_URL` > `OPENAI_BASE_URL` > `https://api.openai.com/v1`。
- **模型**：`--model` / `-m` > `LLM_MODEL` > `gpt-4o-mini`。
- **API 密钥**：`LLM_API_KEY` > `DEEPSEEK_API_KEY` > `DEEPSEEK_KEY`。若三者都未设置或全为空白，CLI 在发出任何 HTTP 请求前打印清晰错误并以退出码 `2` 结束。

库接口 `ChatClient(api_key=...)` 也允许调用方传入内存字符串，便于对接外部密钥管理器或测试；包本身从不打开任何密钥文件。`ChatClient.from_env()` 仅从环境变量解析密钥，CLI 只走这一条路径。

### 服务商配置示例

默认 OpenAI 兼容端点：

```bash
export LLM_API_KEY='<your-key>'
python -B -m llm_tool_loop "用一句话解释什么是递归"
```

使用 DeepSeek 的 OpenAI 兼容端点（覆盖 base URL、模型，并使用兼容的密钥环境变量）：

```bash
export LLM_BASE_URL="https://api.deepseek.com/v1"
export LLM_MODEL="deepseek-chat"
export DEEPSEEK_API_KEY='<your-key>'
python -B -m llm_tool_loop "写一个计算阶乘的 Python 函数"
```

## CLI 用法

```bash
# 纯文本对话（不发送任何工具定义）
python -B -m llm_tool_loop "给一只太空猫起三个名字" --no-tools

# 从标准输入读取提示词；在当前目录启用默认只读工具
cat notes.txt | python -B -m llm_tool_loop - --workspace .

# 指定系统提示词、模型与工作区
python -B -m llm_tool_loop "总结项目笔记" \
  --system "你是一位简洁的技术编辑。" \
  --model "gpt-4o-mini" \
  --workspace ./project

# 显式开启沙箱内写文件工具
python -B -m llm_tool_loop "根据 notes.txt 生成 report.md" \
  --workspace ./project \
  --enable-write

# 显式开启 Python 子进程工具（高风险）
python -B -m llm_tool_loop "用 Python 算一下 2 的 20 次方并解释" \
  --workspace ./project \
  --enable-shell

# 在 stderr 输出聚合 token 用量
python -B -m llm_tool_loop "你好" --show-usage

# 直接运行脚本也可以
python -B llm_tool_loop/__main__.py --help
```

### 主要 CLI 参数

- `prompt`（可选位置参数）：提示词；传 `-` 或管道输入时读取标准输入。交互终端下不传提示词会打印帮助并以 `2` 退出。
- `--base-url` / `--base`：API base URL，也可直接传完整的 `/chat/completions` URL。
- `-m, --model`：模型名称。
- `--system`：系统提示词，默认 `"You are a helpful, accurate, and concise AI assistant."`（中性通用助手）。
- `--temperature`：采样温度（默认 `0.3`，须为有限数值）。
- `--max-tokens`：正整数（默认 `2000`）。
- `--timeout`：HTTP 请求超时秒数（正数，默认 `60`）。
- `--workspace`：作为文件沙箱根的**已存在**目录（默认当前工作目录）。
- `--no-tools`：完全关闭工具定义。
- `--no-web-fetch`：保留只读文件工具，但关闭联网读取工具 `web_fetch`。
- `--enable-write`（别名 `--enable-write-file`）：开启沙箱内的 `write_file`。
- `--enable-shell`（别名 `--enable-python-exec`）：开启高风险的 `python_exec`。
- `--max-tool-rounds`：最大工具调用轮数（正整数，默认 `8`）。
- `--max-context-messages`：每次请求携带的消息数目标上限（非负整数，默认 `80`；`0` 表示不裁剪）。优先丢弃最早的完整对话轮次；开头的 system 消息以及 assistant `tool_calls` 与对应 `role: tool` 回复组成的原子组不会被拆散。
- `--show-usage`：在 stderr 输出聚合后的 token 用量 JSON。

退出码：成功为 `0`；配置、空提示词、沙箱初始化、HTTP、网络、响应格式或超出最大工具轮数错误均为 `2`；键盘中断为 `130`。`argparse` 参数格式错误同样以 `2` 退出。

## 工具与默认开关

| 工具 | 默认状态（工具开启时） | 开启 / 关闭方式 | 行为 |
| --- | --- | --- | --- |
| `read_file` | 开启 | `--no-tools` 全部关闭 | 读取工作区内 UTF-8 文本（输出上限 8000 字符）。 |
| `list_dir` | 开启 | `--no-tools` 全部关闭 | 列出工作区内某目录的直接子项（上限 200 项）。 |
| `web_fetch` | 开启 | `--no-web-fetch` 关闭 | 仅发起 GET 请求 `http://` / `https://` URL，默认超时 15 秒，最多读取 64 KiB。 |
| `write_file` | **关闭** | `--enable-write` | 仅在工作区内创建父目录并覆盖写入 UTF-8 文件。 |
| `python_exec` | **关闭** | `--enable-shell` | 执行 `sys.executable -B -c <code>`，`cwd` 设为工作区，默认超时 10 秒，限制输出长度。 |

请求只包含已开启工具的 schema。即使模型强行请求未开启或未知的工具，循环也只会针对该 `tool_call_id` 写入一条 `ERROR:` 工具结果并回传给模型，绝不执行对应操作。

## 安全沙箱模型与边界

1. **路径包含检查**：统一把反斜杠转换为正斜杠，因此 `..\\escape` 在任何操作系统上都会按目录分隔符检查。拒绝 Windows 盘符相对路径（如 `C:...`）及非本机盘符路径。候选路径通过 `Path.resolve(strict=False)` 解析（跟随已存在的符号链接），再用 `Path.relative_to(工作区根目录)` 做**路径组件级**判断，而不是简单的字符串前缀匹配。因此兄弟目录名前缀（如 `workspace-other`）或 `sub/../../outside` 都无法逃逸。读文件与写文件还不允许把工作区根本身当作目标。
2. **符号链接逃逸**：工作区内指向外部文件或目录的符号链接在 `resolve` 后会落到工作区之外，读写都会被拒绝。
3. **防模型路径越界，不是防恶意本机进程**：该沙箱用于约束模型生成的路径与误操作。同一用户权限下的其他本机进程仍可能直接改文件或制造 TOCTOU（检查后使用）竞态。
4. **`python_exec` 高风险且不是文件系统沙箱**：`--enable-shell` 只设置子进程工作目录、超时，并在子进程环境中剔除常见 API 密钥变量（`LLM_API_KEY`、`DEEPSEEK_API_KEY`、`DEEPSEEK_KEY`、`OPENAI_API_KEY`，不区分大小写）。子进程 Python 代码仍然拥有**你当前 OS 用户的完整权限**，可以读取工作区外文件、访问网络。只应在可信提示词下开启并自行审查风险。
5. **`web_fetch` 的网络可达范围**：模型可以让 `web_fetch` 请求任意 HTTP(S) 地址，包括你机器能够访问的内网或回环服务（SSRF 面）。不希望模型具备这种网络访问能力时，请使用 `--no-web-fetch` 或 `--no-tools`。
6. **凭据保护**：密钥来自环境变量，只放在发往目标 base URL 的 `Authorization: Bearer` 请求头中；不写历史文件，HTTP 错误详情与网络异常字符串都会对密钥做脱敏（替换为 `[REDACTED]`），上游错误响应体在展示前会截断。包含内嵌账号密码、查询串或片段的 base URL 会被拒绝。
7. **资源有界与错误恢复**：工具轮数、单次工具输出长度、读取字符数、网页响应字节数、超时与请求上下文规模都有上限。工具参数不是合法 JSON，或解析后不是 JSON 对象时，会回传工具错误给模型，**不会**静默当成 `{}` 继续执行。

## 库用法

```python
from llm_tool_loop import ChatClient, HTTPStatusError, LLMError

# 从环境变量读取 base URL、模型和密钥
client = ChatClient.from_env(
    workspace=".",
    enable_write=False,
    enable_shell=False,
    max_tool_rounds=6,
)

try:
    result = client.run("列出顶层目录并简单介绍")
    print(result.content)
    print(result.rounds, result.usage)
    for call in result.tool_results:
        print(call["name"], call["id"])
except HTTPStatusError as exc:
    print("HTTP 错误状态码：", exc.status_code)
except LLMError as exc:
    print("客户端错误：", exc)
```

显式传入多轮消息：返回的 `result.messages` 是包含 assistant tool_calls 与 tool 回复在内的完整对话列表。

```python
from llm_tool_loop import ChatClient
import os

client = ChatClient(
    api_key=os.environ["LLM_API_KEY"],
    base_url="https://api.openai.com/v1",
    model="gpt-4o-mini",
    workspace=".",
    enable_tools=False,
)
result = client.run(messages=[
    {"role": "user", "content": "只回复一个词：ready"},
])
print(result.content)
```

库方法抛出异常而不是调用 `sys.exit`：

- `ConfigError`：缺少密钥或 URL/参数不合法。
- `HTTPStatusError`（含 `status_code`、`detail`、`reason`）：上游非 2xx 响应；`.detail` 已脱敏。
- `APIConnectionError`：网络失败、DNS/socket 错误或超时。
- `ResponseFormatError`：响应不是合法 JSON，或缺少 `choices[0].message`。
- `MaxToolRoundsError`：模型不断请求工具并超过 `max_tool_rounds`（不会像旧实现那样静默返回空字符串）。
- `SandboxError`：路径不合法或逃逸工作区（直接调用沙箱解析时抛出；工具调用内部会将其转换为 `ERROR:` 工具结果）。

## 测试

关闭字节码写入运行全部离线测试：

```bash
python -B -m unittest discover -s tests -v
```

测试在后台线程启动绑定 `127.0.0.1` 端口 `0` 的本地 mock 服务，并在清理阶段调用 `shutdown()` 与 `server_close()`。覆盖范围包括：

- 标准 OpenAI `tool_calls` 两轮往返、`tool_call_id` 配对、回传正确文件内容与校验 `Authorization` 请求头；
- 写逃逸尝试（`../escape.txt`、多种嵌套/绝对/符号链接形式）以及外部 sentinel 文件完好性断言；
- `401` / `500` JSON 错误响应（包括错误体回显测试密钥的情况），断言异常字符串与 CLI stderr 均不包含完整密钥；
- 非法 JSON 参数、非对象参数恢复、缺失 tool_call id 补齐、未开启工具拒绝执行、最大轮数耗尽异常；
- 非 JSON / 缺失 choices 响应、子进程超时上界、上下文裁剪保留工具组；
- 纯文本单轮问答、`python -m llm_tool_loop --help`、脚本直跑 `--help`、参数解析，以及缺少密钥时退出码为 `2` 且零 HTTP 请求。

若需启用 GitHub Actions，把 `ci/test.yml` 复制为仓库中的 `.github/workflows/test.yml` 即可。本仓库刻意只把模板放在 `ci/` 下。模板设置了 `permissions: contents: read`，并按 Python 版本矩阵执行同一条 unittest 命令。

## 测试口径与已知边界

- **所有涉及网络交互的测试都只针对本地 mock HTTP 上游（`127.0.0.1`）完成**（基于 `http.server.ThreadingHTTPServer`）。**未使用任何真实 API 密钥进行真实的 DeepSeek 或第三方云端端到端调用**，测试过程不访问公网、不调用真实大模型接口。
- Mock 响应验证的是协议处理、消息顺序、请求头、沙箱强制约束与错误脱敏；它们**不能证明**线上服务可用性、特定模型在真实环境中的工具调用遵循度、限流行为或真实计费表现。
- 客户端发送的是非流式文本聊天请求（`stream: false`）。SSE 流式输出、图片/音频多模态输入以及各服务商私有的推理字段扩展不在当前范围内。
- 在不允许创建符号链接的平台或权限环境（例如未开启开发者模式/符号链接权限的 Windows）下，符号链接逃逸子断言会**内联跳过并打印日志**，不会计入 unittest 的 skipped 统计；目录穿越与 sentinel 完好性断言始终执行。
- `python_exec` 只是带有工作目录、超时和环境变量清理的子进程执行器，**不是**容器、seccomp 配置、虚拟机或文件系统隔离边界。
- DeepSeek 名称与商标归其合法权利人所有。本项目是独立的通用 OpenAI 兼容客户端，与 DeepSeek 或 OpenAI 无隶属或官方背书关系。

## 许可证

MIT，见 `LICENSE`。
