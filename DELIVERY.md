# 交付报告：wavl 转制台（LIST/wavl → 普通 WAV）

日期：2026-12-08　分支：main（工作区改动，未提交）

## 〇、本次修复（v1.1.0）：同名原子换稿串版

**问题**：馆员在宿主机对只读卷中的同名录音做原子替换（`rename(2)`）时，
旧实现的校验遍（`build_plan(path)`）与渲染遍（`render_to_file(path, …)`）
各自重新按路径打开文件，两遍之间若发生换稿，渲染会按**旧稿的段偏移**去
**新 inode** 上读样点——成品 WAV 的采样率（来自旧 fmt）、data 样点与
slnt 延续值（来自新文件）可能拼成一份串版 WAV，且偏移错位还可能触发
误导性的 READ_FAILED。

**修复**（详见 `app/wavl.py`、`app/main.py`）：

1. **一个请求只打开一次原稿**：`GET /convert/{filename}` 在解析文件名后
   打开 fd 一次，新增的 `build_plan_from_file(fd)` 与
   `render_to_file_from_file(fd, plan, …)` 全程共用该 fd 与同一份
   `FileIdentity`（dev/inode/size/mtime_ns）快照。原子换稿改的是目录项，
   已打开的旧 fd 仍指向旧 inode，旧请求因此可交付**完整旧版**。
2. **渲染期逐段身份复核**：每个 data 段拷贝前后及渲染结束时调用
   `ensure_fd_identity`；同 inode 被原地改写（截断/覆盖）会以
   `FILE_REPLACED`（HTTP 409）中止，绝不把两份稿子写进同一个 WAV。
3. **渲染前路径复核**：校验通过后、渲染开始前再 `stat` 一次路径，若
   inode 已换，直接返回 409 `FILE_REPLACED` 请馆员重试（任务允许的
   “只报稿件已更换”分支；渲染开始后才换稿则走“交付完整旧版”分支）。
4. **修订登记与响应头**：`RevisionRegistry` 按 inode 跟踪同名稿修订号，
   成功/错误响应都带 `X-Wavl-Revision`，指标 JSONL 同步记录，便于核对。
5. 演练闸门（`WAVL_DRILL_*` 环境变量，默认不设置、零行为变化）仅用于
   确定性复现竞态，不进入任何生产代码路径。

**保证的不变式**：成品的采样率、data 样点、slnt 延续值来自同一份已校验
原稿；旧请求暂停期间换稿后，新请求重新按路径打开，必然拿到完整新版。

## 一、做成了什么

一个可用 Docker Compose 启动的 FastAPI 服务，把老录音机的 `LIST/wavl`
录音按文件名从**只读卷**读取，转成剪辑台可打开的标准 16-bit 单声道 PCM WAV。

### 交付文件

| 路径 | 作用 |
| --- | --- |
| `app/wavl.py` | 纯标准库核心：RIFF/WAVE 严格解析、两遍式校验+计划、流式展开渲染；fd 版 `build_plan_from_file`/`render_to_file_from_file` + `FileIdentity` 换稿检测 |
| `app/main.py` | FastAPI 应用：`/docs`、`/health`、`/files`、`/convert/{filename}`、`/metrics`；每请求单 fd、渲染前路径复核、修订登记、409 `FILE_REPLACED` |
| `app/metrics.py` | JSONL 指标日志 + `/proc/self/status` RSS 采样（无第三方依赖） |
| `scripts/make_samples.py` | Python 样例生成器：合法 256 MiB 展开版、同源尾部截断版、3 个边界错误夹具、`manifest.json`（期望偏移/哈希） |
| `scripts/make_swap_samples.py` | **换稿演练两版稿生成器**：98 B 等长容器、不同块布局/样点（8000 Hz 两段 vs 16000 Hz 三段），各展开 256 MiB PCM；含同名截断稿与独立转制 SHA 清单 `swap_manifest.json` |
| `scripts/run_swap_drill.py` | **可重复换稿并发演练**：S0 基线摘要 → S1 校验后换稿 409+重试 → S2 暂停换稿旧版/新版各完整 → S3 下载期换稿并发核对 → S4 截断稿 4xx+偏移；全程 RSS ≤128 MiB 断言，产出 `reports/swap_drill.{json,md}` |
| `scripts/client_example.py` | 仅标准库的调用样例：测首字节等待、流式下载、`wave`+SHA-256 核对 |
| `scripts/selfcheck.py` | 离线自检 34 项（含 256 MiB 逐块比对） |
| `scripts/run_trial.py` | 端到端试跑 + RSS/临时文件峰值/TTFB 测量，产出 `reports/measurements.json` 与 `reports/MEASUREMENTS.md` |
| `scripts/run_local.sh` | 无 Docker 时与容器内等价的启动脚本 |
| `tests/test_wavl.py` | 7 个 unittest 快速用例（核心解析/渲染语义） |
| `tests/test_swap_safety.py` | **9 个换稿安全用例**：单 fd 原子换稿渲染旧版、新请求拿新版、原地截断 `FILE_REPLACED`、身份快照、兼容包装 |
| `tests/test_convert_endpoint.py` | **6 个端到端点用例**（TestClient）：修订号、409 路径、截断 400+offset、路径穿越 |
| `Dockerfile` / `docker-compose.yml` / `docker-compose.drill.yml` / `requirements.txt` / `.dockerignore` | 容器化交付；主服务输入卷 `:ro`；drill 编排挂载演练输入/闸门卷并注入 `WAVL_DRILL_*` |
| `samples/input/` | 挂载给服务的只读卷内容（文件本体均为几十~上百字节，256 MiB 靠 slnt 声明展开） |
| `README.md` | 使用与复现说明 |
| `reports/` | 实测记录：`MEASUREMENTS.md`、`measurements.json`、`swap_drill.md/json`、metrics JSONL、控制台输出 |

### 规则落实

- **严格收窄输入**：仅收 16-bit（`wBitsPerSample=16`）、单声道（`nChannels=1`）、
  PCM（`wFormatTag=1`）；必须有一个顶层 `fmt `；音频必须在**唯一**的
  `LIST/wavl` 中，内部只允许 `data`/`slnt`；顶层除 `fmt `、`LIST` 外只允许
  `JUNK`（多个亦可）。其余块型、立体声、8-bit、float、错误 LIST 类型一律拒绝。
- **原样保留**：输出采样率取 `fmt` 原值（样例为老录音机风格的 8000 Hz）；
  `data` 载荷按偏移原样拷贝，不重采样、不做任何处理。
- **slnt 语义**：按声明采样数重复“前一个采样值”；前值来自上一段 `data`
  末 2 字节（连续 slnt / 多段交替链同理）；开头无 data 时用零 `0x0000`。
- **先校验后下载**：请求内第一遍 `build_plan` 遍历全部顶层/LIST 块，
  检查 RIFF 大小、块头完整性、声明范围、2 字节对齐与奇数块填充；
  全部合法后才渲染到 `work/` 临时 WAV，再返回 `FileResponse` 开始下载。
- **错误与偏移**：越界 `OUT_OF_BOUNDS`、截断 `TRUNCATED`/
  `CHUNK_HEADER_TRUNCATED`、缺填充 `MISSING_PADDING` 等均返回 400
  （文件不存在/非法路径为 404/400），JSON 含稳定 `code` 与整数 `offset`
  （块头起点 / 缺失填充位 / EOF），并附 `chunk_offset`、`declared_end`、
  `file_size` 等上下文。接口无状态、临时文件请求结束即删，错误后下一份照常转换。
- **内存有界**：校验只记录段计划（与块数同阶），不读大块 data；渲染使用
  1 MiB 拷贝缓冲和 1 MiB 重复模式缓冲；256 MiB 输出全程不落内存。
- **文件名安全**：只接受输入卷内裸文件名，拒绝分隔符/NUL/`.`/`..`，
  并 `resolve` 后校验仍在卷根内；已实测 `../`、`%2F`、`%5C` 穿越均无法触达卷外文件。

## 二、测到了什么（本机真实执行结果）

环境：Debian 12 容器、Python 3.11.2、FastAPI 0.165.2 / Uvicorn 0.56.0；
**本沙箱没有 Docker 守护进程且无 root**（无 `docker`/`podman`/socket），
因此未能在此处实际执行 `docker compose up`；改为用 Dockerfile 中**完全相同的
启动命令** `python -m uvicorn app.main:app --host 0.0.0.0 --port 8000`，
并以与 compose 一一对应的环境变量/目录挂载运行，`docker-compose.yml`
已通过 YAML 解析与卷/端口/健康检查结构校验。

### 自动化检查

- `python3 -I scripts/selfcheck.py` → **34/34 通过**：
  - 合法版渲染出 268,435,500 B WAV；`wave` 读出 1 ch / 16 bit / 8000 Hz /
    134,217,728 frames；前 8 个样点与源 data 字节一致
    （`0000780010ff680120fe580230fd3412`）；
    其余 134,217,720 个展开采样逐块比对全部为非零延续值 `0x1234`（`\x34\x12`）；
    整文件 SHA-256 = `2530eb4877b993c1c0409b41fd0cbbecfcba87c8dd2bdacb98c912e61aa9ab57`，
    与生成器 manifest 期望一致。
  - 四个错误样例的码与偏移全部命中：截断 `TRUNCATED@96`、
    缺填充 `MISSING_PADDING@49`、越界 `OUT_OF_BOUNDS@48`、
    块头截断 `CHUNK_HEADER_TRUNCATED@36`；
  - 开头 slnt 补零、data/slnt 多段链式延续、立体声/8-bit/float/错误 LIST
    类型/未知块/顶层裸 data/奇数 data/缺 fmt/缺 wavl/坏 magic 全部按预期拒绝。
- `python3 -m unittest discover -s tests` → **22/22 OK**
  （原 7 个核心用例 + 9 个换稿安全用例 + 6 个端点用例）。
- `python3 scripts/run_trial.py`（对运行中的服务）→ **12/12 通过**，
  报告写入 `reports/MEASUREMENTS.md` 与 `reports/measurements.json`。
- `python3 -I scripts/run_swap_drill.py`（换稿并发演练）→ **22/22 通过**，
  报告写入 `reports/swap_drill.md` 与 `reports/swap_drill.json`；
  演练期间服务进程峰值 RSS **49.7 MiB ≤ 128 MiB**。
- `scripts/client_example.py` 对合法版/截断版各实跑一次，输出存于
  `reports/client_example_output.txt`；响应头实测含
  `content-type: audio/wav`、`content-length: 268435500`、
  `content-disposition: attachment; filename="valid_long_silence.wav"`、
  `X-Wavl-Pcm-Bytes: 268435456`、`X-Wavl-Temp-Peak-Bytes: 268435500`。

### 换稿演练实测（256 MiB × 两版，详见 `reports/swap_drill.md`）

演练稿 `rev_a`/`rev_b`：RIFF 容器**严格等长（均 98 B）**，块布局不同
（rev_a：奇数 JUNK 带填充 + LIST 内 data/slnt 两段，8000 Hz；
rev_b：偶数 JUNK 无填充 + LIST 内 data/slnt/data 三段，16000 Hz），
样点与 slnt 延续值不同（`0x1234` vs `-200`/`-2`），各自展开恰为
256 MiB PCM（134,217,728 采样），独立转制 WAV 摘要：

| 版本 | 采样率 | 独立转制 WAV SHA-256 |
| --- | --- | --- |
| rev_a（旧） | 8000 | `2530eb4877b993c1c0409b41fd0cbbecfcba87c8dd2bdacb98c912e61aa9ab57` |
| rev_b（新） | 16000 | `072520f3b5c6790096a6d1db3f35e3672c2764fce96b57ab0965bba2430e5242` |

| 场景 | 实测结果 |
| --- | --- |
| S0 两版各自单独转制 | 大小 268,435,500 B、WAV 参数、SHA-256 全部与独立摘要一致 |
| S1 旧稿校验完、下载前换稿 | 旧请求 **409 `FILE_REPLACED` offset=0**；重试拿到**完整新版**（rev_b 摘要/16000 Hz） |
| S2 旧请求暂停（渲染前）期间换稿 | 旧请求交付**完整旧版**（rev_a 摘要/8000 Hz，fd 钉住旧 inode）；换稿后新请求拿到**完整新版**；两份 WAV 摘要互不相同 |
| S3 旧连接慢速下载期间换稿 | 换稿点在 256 MiB 临时 WAV 完整落盘之后；旧连接完整下载仍为 rev_a 摘要，并发新请求为 rev_b 摘要，两份 WAV 物理参数各自正确 |
| S4 同名换入截断稿（44 B） | 新请求 **400 `TRUNCATED` offset=44**（=manifest 期望文件偏移）；换回合法稿后立即恢复 200 |
| RSS | 宿主 `/proc` 采样峰值 47.9 MiB、服务 VmHWM 49.7 MiB，均 ≤ 128 MiB |

### 任务点名的两项记录（最终干净一轮，详见 `reports/MEASUREMENTS.md`）

| 指标 | 实测值 |
| --- | --- |
| 合法版 WAV 首字节等待（全新服务后第一次转制，客户端收到首个 body 字节） | **397.71 ms**（服务端处理 391.7 ms；响应头 395.4 ms） |
| 热态重复转制首字节等待 | 226.58 ms（客户端样例另测 228.3 ms；多轮观察区间约 227–425 ms，一次磁盘回写竞争下为 831 ms） |
| 合法版下载总耗时 / 吞吐 | 1.15 s / 223 MiB/s（loopback + 落盘 + 哈希） |
| 临时文件峰值占用（宿主 10 ms 轮询 + 服务端 fstat 双记录） | **268,435,500 B = 256.000 MiB**（44 B 头 + 256 MiB PCM），轮询抓到 `wavl-*.wav=268435500`；响应后临时文件已删除，`work/` 只剩 `.gitkeep` |
| 服务进程峰值 RSS（宿主 `/proc` 20 ms 采样） | **49,296 KiB ≈ 48.14 MiB** |
| 服务进程 VmHWM（累计驻留峰值） | 49,300 KiB ≈ **48.15 MiB** |
| 两次合法转制各自的请求内采样 RSS 峰值 | 第一次 47,952 KiB（≈46.8 MiB）；第二次 49,292 KiB（≈48.1 MiB） |
| RSS 上限 | 128 MiB —— 实测余量约 79 MiB（约 2.6 倍），两轮转制均达标 |

> 说明：RSS 统计的是 uvicorn 单进程（容器 `CMD` 即单进程）；
> 试跑客户端、生成器、自检是独立进程，不计入服务进程。

### 端到端错误路径（HTTP 实测）

- `GET /convert/tail_truncated.wav` → 400 `TRUNCATED` `offset=96`，
  消息注明 RIFF 声明结束 98 > 文件 96；
- 紧随其后再次 `GET /convert/valid_long_silence.wav` → 200 且 SHA 一致，
  证明“下一份仍可转”；
- 三个错误夹具经 HTTP 逐一返回与离线一致的 code/offset；
- 不存在文件 → 404 `FILE_NOT_FOUND`；`..\..\etc\passwd` → 400
  `INVALID_FILENAME`；`../` 与 `%2F` 穿越在路由层即 404，未触达文件。
- `/docs` 返回 Swagger UI 页面（200），`/openapi.json` 含
  `/convert/{filename}`；`/files` 列出卷内全部样例。

## 三、怎么复现

```bash
# 有 Docker 的环境（交付主路径）
python3 scripts/make_samples.py
docker compose up --build
# 浏览器打开 http://localhost:8000/docs，对 valid_long_silence.wav 点 Execute

# 换稿并发演练（有 Docker）
python3 -I scripts/make_swap_samples.py work/swap-drill/samples
docker compose -f docker-compose.drill.yml up --build
python3 -I scripts/run_swap_drill.py --mode docker

# 本沙箱已验证的无 Docker 路径（演练脚本会自建带闸门的本地服务子进程）
bash scripts/run_local.sh
python3 scripts/run_trial.py
python3 scripts/client_example.py valid_long_silence.wav
python3 -I scripts/run_swap_drill.py          # 本地子进程模式，默认端口 8011
```

## 四、还有哪些待补 / 已知限制

1. **Docker Compose 未在本沙箱实际启动**：环境无 Docker 二进制/守护进程且
   无 root 安装权限；`docker-compose.yml` 与 `docker-compose.drill.yml`
   已做 YAML 解析与卷/端口/健康检查/环境变量结构校验，应用已用容器内
   同款 uvicorn 命令与等价挂载完整试跑（含 22 项换稿演练）。需在有
   Docker 的机器上执行 `docker compose up --build` 与
   `docker compose -f docker-compose.drill.yml up --build` 做最终容器内确认
   （镜像构建需能访问 PyPI 拉取 `fastapi==0.165.2`、`uvicorn==0.56.0`；
   基础镜像 `python:3.11-slim-bookworm` 需可拉取）。
2. **`/docs` 的 Swagger UI 静态资源默认走 jsDelivr CDN**：浏览器所在网络
   若完全离线，页面外壳可打开但 UI 脚本可能加载失败；API 与
   `/openapi.json` 不受影响，可用 `client_example.py`/curl 试转。
   如需纯离线 /docs，可后续把 swagger-ui-dist 静态资源放进镜像并改
   `FastAPI(docs_url=...)` 本地挂载。
3. **WAV 32 位大小字段上限约 4 GiB**：当前实现对展开后超过
   `0xFFFFFFFF-44` 字节的输入返回 `OUTPUT_TOO_LARGE`；任务样例 256 MiB
   远低于上限。若将来要支持更大录音，需输出 RF64/64-bit WAV（剪辑台支持
   度另测）。
4. **单进程同步端点 + 线程池**：面向馆员单机/单卷工具，顺序转换足够；
   若要并发多份大文件，需评估线程池与磁盘带宽，并可加队列/任务化。
   当前每请求独立临时文件、独立 fd，并发不会互相污染；演练 S2/S3 已实测
   两请求并发下各拿各版、互不串版。
5. **换稿语义边界**：原子 `rename`（馆员标准操作）由 fd 钉 inode 完整
   覆盖；同 inode 原地改写由 `FileIdentity`（size/mtime_ns）拦截并返回
   409。极端情况下 mtime_ns 分辨率不足且 size 不变的原地改写理论上可能
   漏检——只读卷的正常运维只用 rename，不受影响；如需更强保证可加
   内容指纹（代价是全量多读一遍）。
6. **未做鉴权/审计 UI**：按需求是内网只读卷转制工具，未加认证；
   `reports/metrics.jsonl` 记录文件名、修订号、耗时、RSS 与临时峰值，
   可作审计雏形。
7. **改动尚未 git commit**：按约定未主动提交；工作区包含全部新增/修改
   文件，可在核对后提交（提交信息末尾需带
   `Co-Authored-By: Claude Code <noreply@anthropic.com>`）。
8. 大体积下载产物 `reports/out/**/*.wav`（每份 256 MiB）为试跑落地文件，
   已被 `.gitignore` 排除；核对完可删除，不影响任何记录（哈希与数值已入
   报告）。`work/swap-drill/`、`work/venv/`（沙箱内自建的运行环境）同样
   被忽略。
