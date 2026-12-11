# opencode-go-proxy

[English](README.md) · **简体中文**

把任意 OpenCode Go 模型包装成标准的 OpenAI 兼容接口，并附带一个本地看板，
显示 token、费用、延迟，以及最有用的那个指标 —— **每轮对话的提示词缓存命中率**。

零依赖。单文件。Python 3.8+。

```
你的客户端 ──▶ http://127.0.0.1:45104/v1/chat/completions ──▶ opencode.ai
                        │
                        ├─ 看板     http://127.0.0.1:45104/
                        └─ 指标库   metrics.db (SQLite, 重启不丢)
```

---

## 为什么需要它

OpenCode Go 便宜，但大多数客户端只会说 OpenAI 那套协议。这个中转层夹在中间，
并且提供了官方接口没有的东西：**每一次请求的完整记录**，包括有多少 prompt
是从上游前缀缓存里直接命中的。

最后这一点比听起来重要得多。如果你的缓存命中率是 0%，你实际支付的钱大约是
必要花费的 **5–25 倍**。这个项目能告诉你什么时候发生了这种情况，
以及**具体是哪条消息把前缀弄坏了**。

---

## 快速开始

### 1. 拿到 API Key

在 OpenCode 创建一个 API Key，形如 `oc_sk_...`。

上游 key **只在服务端**，客户端永远不自带。一个 key 就能跑起来；
要多个号轮换见[多个上游 Key](#多个上游-key)。

### 2. 配置

```bash
git clone https://github.com/Jayvinz/opencode-go-proxy.git
cd opencode-go-proxy

cp .env.example .env      # Windows 用 copy .env.example .env
# 然后编辑 .env，填入 OPENCODE_API_KEY（或 OPENCODE_API_KEYS）
```

### 3. 启动

**macOS / Linux**

```bash
chmod +x scripts/start.sh
./scripts/start.sh
```

**Windows**

```bat
scripts\start.bat
```

也可以直接跑脚本，三个系统通用：

```bash
python3 proxy.py --port 45104 --log-file cache.log
```

正常会看到：

```
[proxy] 监听     http://127.0.0.1:45104   (v4 / sqlite)
[proxy] 面板     http://127.0.0.1:45104/
[proxy] 数据库   ./metrics.db
[proxy] 缓存诊断 已开启 -> cache.log
```

### 4. 把客户端指过来

向 `http://127.0.0.1:45104/v1/chat/completions` 发送 OpenAI 格式的请求。

```bash
curl http://127.0.0.1:45104/v1/chat/completions \
  -H "Content-Type: application/json" \
  -H "Authorization: Bearer unused" \
  -d '{"model":"deepseek-v4.1-flash",
       "messages":[{"role":"user","content":"你好"}],
       "stream":true}'
```

`Authorization` 里放的是**访问口令**，而且只有在你开了鉴权时才需要 ——
那种情况下把 `unused` 换成口令。上游 key 从不经客户端传递，见
[上游 key 放在哪里](#上游-key-放在哪里)。

### 5. 可选：开机自启

如果希望登录后代理一直在，把它注册成用户级后台服务。一条命令，
不需要管理员权限，也不需要编译：

```bash
python scripts/autostart.py install     # 注册
python scripts/autostart.py status      # 查看是否已注册 / 在跑
python scripts/autostart.py uninstall   # 移除
```

| 平台 | 机制 | 范围 |
|---|---|---|
| Linux | systemd 用户级 unit（`systemctl --user`） | 登录时启动；想开机即启（不登录）加 `loginctl enable-linger` |
| macOS | launchd LaunchAgent（`launchctl bootstrap`） | 登录时启动，异常退出自动重启 |
| Windows | 「启动」文件夹里的 `.vbs` 启动器 | 登录时以后台隐藏方式运行，**无需管理员** |

端口和监听地址都能配，会写进服务定义：

```bash
python scripts/autostart.py install --port 45104 --host 127.0.0.1
```

不传时依次读 `.env` 的 `PORT` / `HOST`，再退回默认值 ——
避免"手动跑在 A 端口、服务却起在 B 端口"这种莫名其妙的问题。

几个值得知道的细节：

- 它记录的是**当前 Python 解释器的绝对路径** —— 想用哪个解释器跑服务，
  就用哪个解释器执行这条命令。虚拟环境也支持。Windows 上如果存在
  `pythonw.exe` 会优先用它，这样连控制台都不会创建。
- **密钥不会写进服务定义。** 服务只是带着你的参数启动 `proxy.py`，
  而 `proxy.py` 在运行时自己读 `.env`。systemd unit 和 launchd plist
  在同用户下是其它进程可读的，把 key 写进去等于泄露。
- Windows 上 `schtasks /Create /SC ONLOGON` 需要管理员权限，所以这里改用
  「启动」文件夹。放的是 **`.vbs` 启动器**，登录时完全隐藏窗口运行 ——
  不是 `.cmd`：实测把 `.cmd` 放进「启动」文件夹会被杀毒软件删掉
  （登录时执行的脚本，是安全软件的重点观察对象，这个判断不算冤枉）。
  `.vbs` 在同样的环境里能存活，而且顺带解决了弹控制台窗口的问题。
  安装时会顺手清掉旧版本留下的 `.cmd`/`.bat`，否则下次登录会启动两份、
  抢同一个端口，其中一份带着 "address already in use" 直接死掉。
- 如果监听地址不是回环、而 `.env` 里又没设 `PROXY_ACCESS_KEYS`，
  它会**拒绝安装** —— 那个组合等于把额度送给整个网段。

以后想改端口或参数，重新跑一次 `install` 覆盖即可。

---

## 上游 key 放在哪里

上游 key **只在服务端**。代理从不接受客户端自带的 key：`X-Upstream-Key`
这类头一律忽略，`Authorization` 在任何模式下都不是上游 key。

为什么这么死板 —— 一旦允许客户端带 key，`Authorization` 在不同配置下就有了
两种含义，失败方式都很难看：访问口令被转发到上游（泄露），或者多 key 池
悄悄没被用上。一个含义比那点灵活性值钱。

顺序固定：

1. 每个请求都由服务端池里的 key 服务（`OPENCODE_API_KEYS`，或单个
   `OPENCODE_API_KEY` —— 见[多个上游 Key](#多个上游-key)）。
2. 池子空着就返回 `503` 并说明原因。这是服务端没配置，不是客户端的问题，
   状态码也如实体现这一点。
3. 如果开了访问鉴权，先要过口令这一关；错误或缺失返回 `401`。

**这里从不校验 key 的格式。** 上游可能是任意 OpenAI 兼容服务，key 长什么样
由**那个服务**决定，在这里判断只会产生假阴性。key 不对就是上游返回 `401`，
代理如实透传，你看到的是上游的原话。

> **升级提示**：以前在客户端里填过上游 `oc_sk_...`（或发过 `X-Upstream-Key`）
> 的，那些值现在会被忽略而不是被使用。请把 key 挪到 `.env`。池子空着时返回
> `503`，不会再有"看起来正常但请求全挂"的中间状态。

### 按调用方分账

开启访问鉴权后，客户端发来的口令会被哈希成短的 caller 标识（**不存明文**），
几个人共用一个代理时仍能看清谁用了多少；没开鉴权时所有人都记成 `default`。

```bash
curl http://127.0.0.1:45104/api/callers?hours=24
```

```json
[{"caller": "caller_ffaceef9", "total": 42, "prompt_tokens": 318204,
  "cached_tokens": 297152, "cache_rate": 0.9337, "allowance_usd": 0.0041,
  "sessions": 7, "models": 2, "last_ts": 1765365000.2}]
```

`caller` 就是 `sha256(口令)[:8]`，明文不会落到数据库里。

### 给代理本身加访问鉴权

现在每个请求花的都是**你的**额度，所以任何能连上端口的人都在花你的钱。
绑到 127.0.0.1 以外（`--host 0.0.0.0`）时必须打开这一层：

```bash
python3 proxy.py --access-key my-secret-token
# 等价地：
PROXY_ACCESS_KEYS=my-secret-token python3 proxy.py
```

之后每个客户端都必须带 `Authorization: Bearer my-secret-token`。
支持多个口令 —— 用逗号或换行分隔，`--access-key` 也可以重复写。
口令错误或缺失返回 `401`，并在消息里说明原因。每个口令各有自己的 caller，
这正是分账能成立的前提。

口令只在本机用 `hmac.compare_digest` 比对，**绝不会被转发给上游**。
这也正是它不能兼作上游 key 的原因：一个头有两个含义，迟早会被发错地方。

哪些入口受保护：

| 路径 | 是否鉴权 |
|---|---|
| `/v1/chat/completions` | 是 |
| `/v1/models` | 是 —— 否则缓存的模型目录会泄露 |
| `/api/*`（面板数据） | 是 |
| `/`（面板页面） | 否 —— 只是静态 HTML，且浏览器得先加载页面才有机会弹口令框 |
| `/health` | 否 —— 反代和监控的存活探针 |

首次打开面板时用 `http://127.0.0.1:45104/?key=my-secret-token`，
它会把口令存进 `localStorage` 并把它从地址栏清掉。

`--public` 强制关闭鉴权，覆盖 `PROXY_ACCESS_KEYS`。这样同一份 `.env`
可以给需要鉴权的部署带口令，同时你本地不开。

默认是关闭的 —— 对本地工具来说是对的，也保证升级不改变既有行为。
绑到非回环地址又没开它时，启动横幅会用四行把这个风险说明白。

### 端口与监听地址

两者都可以配置，命令行 > 环境变量 > 默认值：

```bash
python3 proxy.py --port 45104 --host 127.0.0.1     # 命令行
PORT=45104 HOST=127.0.0.1 python3 proxy.py         # 环境变量（.env 里也行）
```

| `--host` | 谁能访问 | 说明 |
|---|---|---|
| `127.0.0.1`（默认） | 只有本机 | 最安全。单机自用就用它 |
| `0.0.0.0` | 所有网卡，局域网可访问 | 想让手机、另一台机器用就绑这个 |
| `192.168.5.13` | 只那一块网卡 | 多网卡时精确指定 |

默认端口是 **45104**，刻意选的冷门值。`8000`、`8080`、`8787`、`3000`
是各种开发工具的常驻默认端口，撞上之后报的只是 "address already in use"，
很难联想到是别的软件占着。45104 也避开了 49152+ 的临时端口段
（那里由系统随机分配，更容易被抢）。
端口被占用时换一个即可，不用改代码。

#### 端口被占用时会发生什么

启动时会先用独占 socket 探一次端口。被占就**立刻退出（退出码 1）**，
并把占用者的身份打进控制台和日志文件 —— 不是丢一句
`address already in use` 让人自己猜：

```
[proxy] 启动失败: 端口 127.0.0.1:45104 无法绑定 (...)
[proxy] 端口 45104 上已经有一个本程序的实例在运行
[proxy]   数据库 /home/me/opencode-go-proxy/metrics.db
[proxy]   会话数 1
[proxy]   PID      28820
[proxy]   进程     python.exe
[proxy]   路径     C:\Users\me\miniforge3\python.exe
[proxy]   启动于   2026-12-10 21:25:11
[proxy]   命令行   "python.exe" proxy.py --port 45104 --log-file cache.log
[proxy]   结束它   taskkill /PID 28820 /F
[proxy] 处理: 先结束上面那个实例再启动; 或换端口 --port 45105
```

几个刻意的设计：

* **会区分"自己人"和"别人"。** 探测到端口上跑的是本程序时，它会先请求
  一次 `/health`，认出那是上一次启动后没退出的实例，并报出它用的数据库和
  会话数。这种情况该做的是结束旧实例 —— 换端口会让两个实例各写一个库，
  面板里的数据看起来像丢了一半。
* **报的是可执行的命令，不是 PID 编号。** 拿到 `28820` 之后还要自己
  `tasklist | findstr` 才知道是什么，那等于没说。所以进程名、exe 路径、
  启动时间、命令行一次给全，最后附一条能直接粘的结束命令。
* **失败也写日志。** 自启场景没有控制台，事后唯一能确认原因的地方就是
  日志文件。所以这条失败信息以 `===== 启动失败 port=45104 =====` 开头
  落盘。
* **不允许两个实例共享端口。** 代理显式关闭了 `allow_reuse_address`。
  Windows 上 `SO_REUSEADDR` 的语义与 Linux 相反 —— 它允许**两个进程绑定
  同一端口**，连接被随机分发。这曾经造成"面板有时能打开、有时连接中断"，
  极难归因。现在冲突会在启动那一刻暴露。

绑到非回环地址时，启动横幅会直接打出**本机的局域网地址**，抄给客户端就能用：

```
[proxy] 监听     http://192.168.5.13:45104   (v5 / sqlite)
[proxy] 绑定     0.0.0.0:45104 (对外可访问)
```

如果不配鉴权就绑到 `0.0.0.0`，代理会明确警告 —— 因为任何能访问该端口的人
都会花你的额度：

```
[proxy] !! 警告: 监听地址是 0.0.0.0, 且未启用下游访问鉴权
[proxy] !! 任何能访问此端口的人都会用你的默认 key 花你的额度
[proxy] !! 建议加 --access-key <口令> 或设置 PROXY_ACCESS_KEYS
[proxy] !! 只想本机用 -> 改回 --host 127.0.0.1
```

`scripts/autostart.py install --host 0.0.0.0` 比这更严格：`.env` 里没有
`PROXY_ACCESS_KEYS` 时它**直接拒绝安装**，不会留一个"下次登录才暴露"的隐患。

> 防火墙另说。Windows 首次监听新端口会弹"是否允许访问网络"，
> 不点允许则只有本机能连 —— 这是系统层，和代理配置无关。

---

## 多个上游 Key

一个 key 够用，直到它在中途被用完。代理可以同时持有多个 key，按两种策略轮换
（`--key-mode` / `OPENCODE_KEY_MODE`）：

| 模式 | 行为 | 适合 |
|---|---|---|
| `serial`（默认） | 永远先用配置里的第一个，用尽才换下一个 | 每个号有月度额度，想一个一个烧完 |
| `balance` | 按**会话 id** 哈希固定到某个 key（rendezvous 哈希） | 想用多个号叠吞吐，又不想伤缓存 |

`balance` 故意不是轮询。上游是**前缀缓存**，一个会话中途换 key 等于换掉整段
前缀，那一轮费用会涨 5–25 倍。rendezvous 哈希让会话固定在一个 key 上；某个 key
掉线时，只有原本落在它上面的会话会迁移，其他会话原地不动。

在 `.env` 里配置（逗号或换行分隔，`label=key` 里的 label 可省）：

```bash
OPENCODE_API_KEYS=main=oc_sk_aaaa, backup=oc_sk_bbbb
OPENCODE_KEY_MODE=serial
```

label 就是面板上显示的名字。key 本身可能带 `=`（base64 补齐），所以
`label=key` 的切分很保守 —— 只有"前缀像标签、后半段足够长、且后半段不以 `=`
开头"时才当分隔符；其余情况整串都是 key，`oc_sk_abc==` 不会被切坏。

也可以在命令行上给，可重复：

```bash
python3 proxy.py --api-keys main=oc_sk_aaaa --api-keys backup=oc_sk_bbbb
```

原有的 `OPENCODE_API_KEY` 仍然有效，会被当成"只有一个 key 的池"，老配置不受影响。

### 淘汰由上游判决，不靠猜

| 上游返回 | 状态 | 处理 |
|---|---|---|
| `402`，或错误体里提到 quota / balance / credit 的 `429` | `exhausted` 额度耗尽 | 长冷却：15 分钟起，逐次翻倍到 6 小时 |
| 不含上述字样的 `429` | `cooling` 限流冷却 | 短冷却：20 秒起，逐次翻倍到 10 分钟 |
| `401`，或不含额度字样的 `403` | `invalid` 无效 | 冷却 6 小时 |
| 其他（`5xx`、超时、断连） | 不变 | 是上游出问题了，不是 key 的问题 |

冷却到期的 key 不会立刻被当成健康：它会进入**待验证**，只放行一次试探请求，
成功才转回 `active`，再失败就换更长的冷却。状态会持久化进 `metrics.db`，
重启不会把一个已被上游拒绝的 key 重新复活。

请求撞到失效的 key 时，会在**同一次请求内**换下一个 key 重试。这里安全的原因
是 `401/402/403/429` 都发生在生成之前，上游没有产出 token，不会二次计费。
换 key 的次数有上限（3 次），全挂的池子快速失败，而不是把上游打满。

所有 key 都不可用时返回 `503`，并把每个 key 的状态和剩余冷却写在错误里。
一个 key 都没配时也是同样的 `503` —— 代理照常启动、面板可用，但 `/v1`
会老实承认自己没有可花的额度。

### 面板上

新增的 **上游 Key** 表列出每个 key 的掩码、状态、冷却倒计时、请求/token/额度
用量、最近使用时间与最近错误，并带启用/停用按钮。请求明细多了一列 `Key`，
工具栏的筛选（以及 CSV 导出）可以只看某个 key。

---

## 客户端配置

<details>
<summary><b>WorkBuddy / CodeBuddy</b></summary>

设置 → 模型 → 添加自定义模型：

| 字段 | 值 |
|---|---|
| 提供商 | 自定义 / Custom |
| 接口地址 | `http://127.0.0.1:45104/v1/chat/completions` |
| API Key | 开了访问鉴权就填口令；没开随便填（如 `unused`） |
| 模型名称 | 代理支持的任意 id，如 `deepseek-v4.1-flash` |
| **自定义协议** | **必须开启** |
| 工具调用 | 开 |
| 推理模式 | 开，档位 `low/high/max` |
| 最大输入 | `1000000` |
| 最大输出 | `384000` |

**「自定义协议」这一项不能漏。** 开启后客户端才会按你填的地址原样发请求；
关闭状态下它会把路径改写成标准的 `/chat/completions`，地址就错了。
</details>

<details>
<summary><b>OpenAI Python SDK</b></summary>

```python
from openai import OpenAI

client = OpenAI(base_url="http://127.0.0.1:45104/v1", api_key="unused")

r = client.chat.completions.create(
    model="deepseek-v4.1-flash",
    messages=[{"role": "user", "content": "你好"}],
)
print(r.choices[0].message.content)
```
</details>

<details>
<summary><b>其它 OpenAI 兼容工具</b></summary>

把 base URL 设成 `http://127.0.0.1:45104/v1`，API Key 随便填。
Cline、Continue、LiteLLM、各种编辑器的 OpenAI 接入都能用。
</details>

---

## 看板

代理运行时打开 <http://127.0.0.1:45104/>。

- 按模型统计 token 与费用，时间窗口可选
- 上游 Key 表：状态、冷却倒计时、逐 key 用量、启用/停用
- 请求明细可按模型、状态**和上游 key**筛选
- 今日 / 本月累计卡，带环比（对比昨日、上月）与月度进度条
- token 数量自适应单位：不足 1000 显示个数，之后按 K / M / B / T 缩位，悬停可看精确值
- 逐请求明细：首字延迟、总耗时、吞吐、缓存命中率、状态码
- **速度分两个口径，不混用**：面板主数字是**纯解码**（输出 token ÷ 生成耗时，去掉首字），
  因为要横向比较上游/中转的吐字能力，它不受首字等待干扰；**端到端**（输出 ÷ 总耗时，
  含首字）放在副行和表格悬停里。实测负载首字能占一半墙钟时间，两者差 1.9 倍，
  所以表头写的是「解码 t/s」而不是裸的「速度」，免得再被误读成体感速度
- 在飞流式请求的并发数
- CSV 导出（`/api/export.csv`），Excel 打开中文不乱码
- 启动时自动从上游同步模型目录

数据全部落在 `metrics.db`，重启不丢。不会上传到任何地方。

### 接口一览

| 接口 | 用途 |
|---|---|
| `GET /` | 看板 |
| `GET /health` | 存活探针，不打上游 |
| `GET /api/summary?hours=24` | 汇总 |
| `GET /api/requests?limit=200&model=&status=&key=` | 请求明细，可按单个 key 过滤 |
| `GET /api/keys?hours=24` | 上游 key 状态与用量 |
| `POST /api/keys` | `{"kid": "...", "action": "enable"\|"disable"}` |
| `GET /api/models` | 模型目录 |
| `GET /api/breakdown?hours=24` | 逐模型聚合 |
| `GET /api/periods?model=` | 时间分桶 |
| `GET /api/cache-report` | 缓存诊断汇总 |
| `GET /api/callers?hours=24` | 按调用方分账 |
| `GET /api/export.csv?hours=24&key=` | CSV 导出 |
| `POST /v1/chat/completions` | 代理主入口 |
| `GET /v1/models` | 透传模型列表 |

---

## 提示词缓存：这一节值得读

上游缓存是**前缀缓存**：从你请求的最开头开始，一块一块地匹配以前见过的文本。
由此推出一条决定一切的结论：

> **易变文本放在 prompt 开头，整个缓存全废。
> 同样的文本放到末尾，几乎不花钱。**

在本代理上实测（真实上游）：

| 布局 | 缓存命中 | 每轮花费 |
|---|---|---|
| `[19:16]` 时间戳在 system prompt **开头** | **0%** | `$2.1771e-04` |
| 同样的时间戳放在最后一条 user 消息**末尾** | **96%** | `$1.459e-05` |

挪一个字符串，**差 15 倍**。

其它实测结论：

- 缓存粒度约 **1k token**，更短的 prompt 永远不会命中。
- `cached_tokens` 多数落在 1152 的整数倍，但块大小并不稳定
  （384 / 896 / 1280 都出现过），所以不要硬编码。
- 健康的长对话命中率在 **94–99%**，每轮只为新增的那点内容付费
  （通常 500–3000 token）。
- 任何对话的第一轮必然是全额 miss，这个躲不掉。

### 本代理做了什么

它**不改写你的 prompt**。内容归一化会破坏语义 —— 把日期替换成占位符会得到
`"今天是 \x00，请帮我"`，把这种东西转发给模型，比缓存 miss 更糟。

它做的是另外两件事：

1. **稳定的会话 id。** 用前缀链指纹，让会话 id 跨轮次、跨模型切换都保持不变，
   上游才能把它看成同一段连续对话。
2. **诊断。** 每次请求都和历史上最相似的那一轮比对，指出第一条分叉的消息。

### 看懂日志

```
[CACHE] ok    sid=ses_872fed9467bc hit= 98.7% prompt=41373 cached=40832 msgs=4(2)  | cached 增长 -> 前缀正常复用
[CACHE] MISS! sid=ses_91c60860bc02 hit=  0.0% prompt=1476  cached=0     msgs=2(2)
              分叉@0 role=system '当前时间 20:15:33 …' [sid已变] | 缓存从有到无 -> 前缀被破坏
[CACHE] !!!! 首条即分叉: 整条前缀作废, 这是最坏情况
```

分级含义：

| 标记 | 含义 |
|---|---|
| `init` | 首轮或 prompt ≤ 1k token —— miss 是物理规律，不是 bug |
| `ok` | 缓存正常复用 |
| `MISS!` | 缓存掉了或被破坏 —— 这是真问题，并附上肇事的那条消息 |

### 日志模式：prod 与 debug

默认是 **prod** —— 只留精炼结论：每轮一行 `[CACHE]`，加上告警和错误。
挂一周也只有一个文件、几千行，`grep MISS!` 就能复盘。

排查"慢在哪一段"时切到 **debug**，会多出三类行：

```bash
python3 proxy.py --log-mode debug --log-file app.log
```

```
[REQ ] e1b3247918 gpt-x stream=1 msgs=2 chars=9734 mod=text sid=ses_650b327985cc63 match=0 caller=default prep=0.7ms
[UP  ] e1b3247918 status=200 hdr=1.7ms acq=0.0ms conn=reuse
[TIME] e1b3247918 prep=0.7 acq=0.0 hdr=1.7 ttft=1.8 gen=812.4 total=815.0ms | in=6410 cached=5760 out=142 decode=174.8tok/s
```

`[TIME]` 把一次请求拆成五段，因为"总耗时 8 秒"无法定位：

| 段 | 含义 | 大了说明什么 |
|---|---|---|
| `prep` | 读请求体、JSON 解析、会话识别、缓存比对、序列化 | 图片/长文本序列化开销，或指纹比对退化 |
| `acq` | 从连接池取连接 | `conn=new` 且数值大 = 每次都在重新 TLS 握手 |
| `hdr` | 交给上游 → 上游响应头到达 | 上游排队或 prefill 慢，不是你的问题 |
| `ttft` | → 第一个有内容的 token | 与 `hdr` 差距大说明上游在慢慢吐字 |
| `gen` | `ttft` → 流结束 | 纯解码时间，用来算 `decode` 吞吐 |

`decode` 前面的 `~` 表示**非流式**请求：那种情况下拿不到真实首字时刻，
只能用总耗时近似，数值会偏低（含上游排队）。别把它当成解码卡死。

### 日志轮转

```bash
python3 proxy.py --log-file app.log --log-max-mb 8 --log-backups 3
```

达到 `8MB` 时 `app.log` → `app.log.1`，旧的 `.1` → `.2`，超出的最旧一份删除，
总占用上限约 `8MB × 4`。这是常驻进程，不设上限会一直长到写满磁盘 ——
而写满磁盘的后果是 SQLite 也写不进去，等于整个代理失效。

- `--log-max-mb 0` 表示不限（不建议长期这样跑）
- `--log-backups 0` 表示不留备份，直接清空当前文件

轮转与写入在同一把锁里完成，多线程/并发流式请求不会产生半行拼接。
启动时以追加方式打开，**不会**截断已有日志 —— 重启前的现场是最值钱的部分。

### 离线报告

```bash
python3 analyze_cache.py --hours 24
```

```
窗口: 最近 24h    样本: 60 次请求
prompt 总量 1,012,297   cached 总量 920,320   按 token 命中率 90.9%

Go 实耗合计 $0.012852
若无缓存需 $0.066786  已省 $0.053934 (81%)

【真问题】缓存被破坏 (上一轮有命中, 这一轮归零 -> 前缀被改):
  次数  轮次  命中率   prompt总量  sid
  1     3     26%      4,428       ses_91c60860bc02481e547a
  排查方向: system prompt 里是否带了时间/随机 ID/用户昵称等易变文本;
            历史是否被中间件改写或裁剪。
```

`--csv out.csv` 可导出明细。

---

## 命令行参数

```
python proxy.py [选项]

  --port N              监听端口                  (默认 45104, 环境变量 PORT)
  --host ADDR           绑定地址                  (默认 127.0.0.1, 环境变量
                                                  HOST; 0.0.0.0 = 局域网可访问)
  --db PATH             SQLite 路径               (默认 ./metrics.db)
  --log-file PATH       缓存诊断日志              (默认只输出到控制台)
  --session-mode MODE   prefix | first-user | off (默认 prefix)
  --max-sessions N      指纹环大小                (默认 1024)
  --no-strip            指纹中不归一化易变文本
  --no-sync             启动时不拉模型目录
  --api-keys KEY        服务端上游 key, 可重复; 支持 "[LABEL=]KEY"
                        (覆盖 OPENCODE_API_KEYS)
  --key-mode MODE       serial | balance        (默认 serial,
                                                  环境变量 OPENCODE_KEY_MODE)
  --access-key KEY      启用下游访问鉴权, 客户端需带该口令 (可重复)
  --public              强制关闭访问鉴权, 覆盖 PROXY_ACCESS_KEYS
  --log-mode MODE       prod | debug            (默认 prod)
  --log-max-mb N        单个日志文件上限, 单位 MB (默认 8, 0 为不限)
  --log-backups N       轮转保留份数              (默认 3, 0 为直接清空)
  --debug               等同 --log-mode debug
```

环境变量：`OPENCODE_API_KEY`（单 key）、`OPENCODE_API_KEYS`（多 key 列表）、
`OPENCODE_KEY_MODE`（`serial` / `balance`）、`PROXY_ACCESS_KEYS`（可选）、
`PORT`、`METRICS_DB`、`PROXY_LOG`、`OPENCODE_UPSTREAM`、
`OPENCODE_UPSTREAM_MODELS`。至少配一个上游 key，否则 `/v1` 不可用 ——
客户端不能自带。

---

## 性能说明

这是一个纯 Python 的 `ThreadingHTTPServer`，看着朴素，但这是**刻意的** ——
它根本不是瓶颈。真实负载实测（48 次请求，114 万 prompt token）：

| 指标 | 值 |
|---|---|
| 代理 10.6 分钟累计 CPU 时间 | 1.91 秒（约 0.3%） |
| 代理单请求开销 | **0.03 毫秒** |
| 上游首字延迟 (p50) | 1812 毫秒 |
| 内存 | 48 MB |

代理 99.97% 的生命都在等网络。换成 Go 或 Rust，1812 毫秒会变成
1811.97 毫秒。

真正值得优化、并且已经优化过的：

| 问题 | 优化前 | 优化后 |
|---|---|---|
| 每请求 commit（fsync） | 5,318 op/s | 32,948 op/s |
| 看板轮询对写入的影响 | **−81%** | **−0.1%** |
| 重建指纹（100 条 / 458KB） | 19 毫秒 | 0.23 毫秒 |
| TLS 握手 | 370 毫秒/次 | 0（连接池复用） |

`python3 bench.py` 跑组件级压测，`bench_live.py` 跑端到端。都可独立运行。

---

## 不花额度做测试

附带两个 mock 上游：

```bash
# 普通 mock，固定回复
python3 mock_upstream.py --port 8899

# 缓存感知 mock：模拟前缀块缓存语义
python3 mock_cache_upstream.py --port 8899

# 把代理指向它
OPENCODE_API_KEY=dummy \
OPENCODE_UPSTREAM=http://127.0.0.1:8899/v1/chat/completions \
OPENCODE_UPSTREAM_MODELS=http://127.0.0.1:8899/v1/models \
python3 proxy.py --port 8792 --db ./test.db --no-sync --log-file test.log
```

用来验证诊断逻辑，或者在不碰真实账户的情况下开发。

### CI 跑的那几个脚本，本地也能跑

CI 在 Linux / macOS / Windows 上跑下面这几个脚本。
你也可以直接跑 —— 都不需要 key，也不联网：

```bash
python scripts/ci_stdlib_only.py          # 全项目不引入任何第三方库
python scripts/ci_e2e_cache.py            # 自己拉起两个 mock，断言缓存复用
python scripts/ci_access_key.py           # 访问鉴权的组合矩阵
python scripts/ci_key_pool.py             # 多 key 选择 / 淘汰 / 持久化 / 过滤
python scripts/ci_autostart.py            # 自启定义文件的生成
PYTHONIOENCODING=gbk python scripts/ci_gbk_stdout.py   # Windows 专用回归
```

`ci_e2e_cache.py` 会自己启动 mock 和代理，轮询健康接口而不是固定 sleep，
结束时无条件清理进程。第二轮没拿到 cached token 就以非零码退出。

`ci_access_key.py` 覆盖鉴权矩阵：未开启（`Authorization` 被忽略）、开启且有/无
服务端 key、`PROXY_ACCESS_KEYS` 配多个口令、`--public` 覆盖它，以及哪些入口受
保护。它的 mock 上游会记录收到的 `Authorization`，因此能直接断言出网的是池里的
key —— 既不是访问口令，也不是客户端发来的任何东西。

`ci_key_pool.py` 覆盖多 key 的判定口径：`label=key` 的解析边界（base64 结尾的
`=` 不能被当分隔符）、串行顺序与淘汰后切换、负载均衡的会话粘性与淘汰后的迁移、
402/429/401 同 5xx 的区别对待、状态落库后重启恢复，以及按 key 过滤与 CSV。

> Python 3.8 支持不是写着好看的。`dict[str, int]` 这类注解在 3.8 上会在
> **定义函数时**就抛 `TypeError`，所以用到它们的文件都带了
> `from __future__ import annotations`。CI 会在缺失时直接失败，
> 而不是留给 3.8 用户去踩。3.8 那条腿固定在 `ubuntu-22.04` ——
> 更新的 Ubuntu runner 已经不再提供这个版本。

---

## 安全说明

- **上游 key 只留在服务端。** 从环境变量（`.env`）读取，除了发给上游，
  不会发往任何其它地方。客户端不能自带 key，客户端发来的任何东西都不会被
  当作上游 key 转发出去。
- **key 从不落库。** 只有 `sha256(key)[:8]` 进数据库，用来按调用方分组、
  以及标记 key 池里的状态。即使 `metrics.db` 泄露也不含凭据 —— 面板上看到的
  只是掩码（`oc_sk_…a1b2`）。
- **`.env` 已被 git 忽略**，`*.db`、`*.log` 同理，请不要提交。
- **默认只绑 `127.0.0.1`**，同网段的机器访问不到。如果把 `--host` 改成
  `0.0.0.0`，等于公开了一个花你钱的接口 —— 请先把 `--access-key`
  （或 `PROXY_ACCESS_KEYS`）设上。当"配了上游 key + 监听地址不是回环 +
  未开启鉴权"三者同时成立时，代理会在启动时明确告警。
- **访问鉴权默认关闭。** 对本地工具来说这是刻意的，也保证了升级不改行为。
  开启后口令只在本机用 `hmac.compare_digest` 比对，绝不会转发给上游。
- **它不是一套完整的认证系统。** 只是一个共享口令白名单：没有账号体系、
  没有过期、没有限流、没有锁定，比对的是你手工维护的一串明文。
  真要公网部署，请在前面放一个真正做认证的反向代理，代理本身留在回环上。
- 如果 key 泄露了，立刻去 OpenCode 吊销。**一旦进过 git 历史，即使后来删掉
  也要当作已泄露处理。**

---

## 已知限制

- **只面向 OpenCode Go。** 上游地址是 OpenCode 专用的。两端都走 OpenAI 格式，
  所以把 `OPENCODE_UPSTREAM` 指向别的兼容服务大多也能用，但模型目录和
  费用口径是按 OpenCode 调的。
- **默认按流式设计。** 非流式也能用，但部分上游的非流式响应不带 `usage`；
  对流式请求代理会自动注入 `stream_options.include_usage`，保证拿得到 token 数。
- **不改写工具调用。** 消息逐字节转发。模型不支持的能力，代理不会伪造。
- **单进程。** 没有集群模式。几十个并发流没问题，不是为几百个客户端设计的。
- **费用是估算。** 来自上游 `usage` 字段。以 OpenCode 账单页为准。

---

## 参与贡献

欢迎提 issue 和 PR。如果你要改缓存相关逻辑，请附上压测数据或日志片段说明
改前改后 —— 这个代码库有个习惯：看起来"显然正确"的优化，实测往往是错的。

### CI 做什么，发布什么产物

两个工作流：

**`ci.yml` —— 只跑测试，不发布任何东西。** 每次 push 和 PR 触发，
覆盖 Linux（Ubuntu 22.04 与 latest）和 Windows，Python 3.8 / 3.12：

| 步骤 | 检查什么 |
|---|---|
| 语法 | 所有脚本能编译 |
| PEP 585 注解 | 必须被 `from __future__ import annotations` 覆盖，否则 3.8 上 import 就炸 |
| 零依赖 | 全项目没有任何第三方 import |
| 缓存复用 | 同一请求发两次，第二次必须报告 cached token |
| 访问鉴权 | 开/关矩阵，并断言口令绝不会被发往上游 |
| key 池 | 串行顺序、会话粘性均衡、淘汰判定、重启恢复、按 key 过滤 |
| GBK 控制台 | 无法编码的输出不会让进程崩溃 |

**刻意没有配 macOS runner。** 托管 macOS 按 10 倍计费，而且队列经常分配不到
机器 —— 任务一直 pending，最后被 cancelled，得到一个和代码毫无关系的红叉。
这个项目没有 macOS 特有的东西：Python 本身是可移植的，shell 脚本有语法检查。

**`release.yml` —— 只在打 tag 时发布。** push 一个 `v1.2.3`，它会先重跑测试，
然后把三个压缩包挂到 GitHub Release：

```
opencode-go-proxy-v1.2.3-linux.tar.gz
opencode-go-proxy-v1.2.3-macos.tar.gz
opencode-go-proxy-v1.2.3-windows.zip
SHA256SUMS.txt
```

**这些是源码包，不是编译好的二进制。** 这是刻意选的。项目零依赖，
用 PyInstaller / Nuitka 打包会额外引入：每平台一套构建矩阵、Windows 上
为避免 SmartScreen 警告所需的代码签名、以及更慢的下载 —— 最后得到一个和
`git clone` 行为完全一样的东西。分平台打包的唯一理由是行尾符
（`start.sh` 必须是 LF）和启动脚本要对得上。

如果你确实想要单文件可执行程序，`pyinstaller --onefile proxy.py` 是能用的，
只是本仓库不这么发。

## 许可证

MIT，见 [LICENSE](LICENSE)。
