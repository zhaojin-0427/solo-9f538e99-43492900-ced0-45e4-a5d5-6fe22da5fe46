# wavl 转制台（LIST/wavl → 普通 WAV）

把老录音机导出的 `LIST/wavl` 录音转成剪辑台（Premiere / DaVinci / 剪映 /
Audacity 等）可直接打开的**普通 16-bit 单声道 PCM WAV**。服务用 FastAPI
实现，按文件名从**只读输入卷**读取；校验通过后才下载，错误带文件偏移，
失败不影响下一份转换。

## 支持的输入子集（严格白名单）

- 顶层必须是 `RIFF/WAVE`；
- 恰好一个 `fmt ` 块：`wFormatTag=1`（PCM）、`nChannels=1`、
  `wBitsPerSample=16`，并校验 `nBlockAlign=2`、`nAvgBytesPerSec=采样率×2`；
- 音频位于**唯一**的顶层 `LIST`，其类型必须是 `wavl`；
- `LIST/wavl` 内部只允许 `data` 与 `slnt` 块（可交替出现多段）；
- 顶层除 `fmt `、`LIST` 外只允许 `JUNK`（可有任意个，块边界与填充仍校验）；
- 所有块按 2 字节对齐：奇数长度块必须有 1 字节填充；RIFF/LIST 声明范围
  不得越出文件或外层容器。

转制语义：

- 采样率、`data` 中的样点**原样保留**（不重采样、不改写）；
- `slnt` 载荷是 4 字节小端采样数 N：输出 N 个采样，每个都延续**前一个
  采样值**（即上一段 `data` 末样点；连续 `slnt` 链同理）；
- 若 `slnt` 出现在任何 `data` 之前（开头无前值），补零 `0x0000`；
- 输出是单个 `data` 块的标准 44 字节头 WAV（大小字段按展开后字节写定）。

错误响应统一为 HTTP 400（文件不存在为 404）：

```json
{
  "ok": false,
  "filename": "tail_truncated.wav",
  "code": "TRUNCATED",
  "message": "RIFF 声明容器结束于偏移 98，但文件仅 96 字节（尾部截断或声明越界）",
  "offset": 96,
  "declared_end": 98,
  "file_size": 96
}
```

`code` 包括 `TRUNCATED`、`OUT_OF_BOUNDS`、`MISSING_PADDING`、
`CHUNK_HEADER_TRUNCATED`、`BAD_RIFF_MAGIC`、`BAD_WAVE_MAGIC`、
`UNSUPPORTED_FORMAT`、`UNSUPPORTED_LIST_TYPE`、`UNEXPECTED_CHUNK`、
`UNEXPECTED_TOP_CHUNK`、`MISSING_FMT`、`MISSING_WAVL`、`BAD_DATA_SIZE` 等。

## 用 Docker Compose 启动（交付主路径）

```bash
# 1) 生成样例（仓库已附带生成好的小样例，可跳过；重新生成会覆盖 samples/input）
python3 scripts/make_samples.py

# 2) 构建并启动（输入目录以 :ro 只读挂载到 /data/input）
docker compose up --build

# 3) 浏览器打开 Swagger，从 /docs 试转
open http://localhost:8000/docs
```

在 `/docs` 找到 `GET /convert/{filename}` → **Try it out** → 输入文件名：

| 文件名 | 结果 |
| --- | --- |
| `valid_long_silence.wav` | 200，下载普通 WAV：输入仅 98 B，展开后 PCM 恰为 **256 MiB**（8000 Hz/16-bit/单声道，134,217,728 帧）；长静音全部延续非零末样点 `0x1234` |
| `tail_truncated.wav` | 400 `TRUNCATED`，`offset=96`（同源文件砍掉尾部 2 字节） |
| `error_oob.wav` | 400 `OUT_OF_BOUNDS`，`offset=48`（data 声明 100 B 越界） |
| `error_padding.wav` | 400 `MISSING_PADDING`，`offset=49`（奇数 JUNK 缺填充） |
| `error_trunc.wav` | 400 `CHUNK_HEADER_TRUNCATED`，`offset=36`（块头被截断） |

也可以用命令行：

```bash
curl -OJ http://localhost:8000/convert/valid_long_silence.wav
curl -s http://localhost:8000/convert/tail_truncated.wav | python3 -m json.tool
```

## Python 客户端样例（仅标准库）

```bash
python3 scripts/client_example.py valid_long_silence.wav
python3 scripts/client_example.py tail_truncated.wav
# 可选：--base http://localhost:8000 --out reports/out
```

客户端流式下载（不把 256 MiB 读进内存），打印 WAV 首字节等待、
SHA-256，并用 `wave` 核对参数、对照 `samples/input/manifest.json` 校验。

## 无 Docker 时的本地等价运行

```bash
python3 -m pip install --user -r requirements.txt   # 或使用已有 FastAPI 环境
bash scripts/run_local.sh                            # 等价于容器内的 uvicorn 命令
python3 scripts/run_trial.py                         # 端到端试跑 + 测量 + 出报告
```

`scripts/run_local.sh` 用与 Compose 相同的环境变量，把
`samples/input`、`work`、`reports` 对应到容器的 `/data/input`、
`/data/work`、`/data/reports`。

## 测试与自检

```bash
python3 -I scripts/selfcheck.py     # 34 项离线断言：256MiB 展开逐块核对、SHA、全部错误偏移、语义边界
python3 -m unittest discover -s tests -v   # 7 个快速单元测试
python3 scripts/run_trial.py        # 对运行中的服务做 12 项端到端检查并写 reports/MEASUREMENTS.md
```

## 内存与磁盘策略

- 校验遍只记录段偏移/长度与 slnt 采样数，不读取大块 `data` 内容；
- 渲染用 1 MiB 拷贝缓冲与 1 MiB 重复模式缓冲，内存与录音时长无关；
- 转换先写到 `work/` 下的临时 WAV，成功后由 `FileResponse` 发送，
  响应结束后后台删除临时文件；
- 服务进程峰值 RSS 实测约 **48.5 MiB**（上限 128 MiB，见
  [`reports/MEASUREMENTS.md`](reports/MEASUREMENTS.md)）；
- 合法版临时文件峰值 = 输出大小 **268,435,500 B（256.00 MiB）**。

## 目录结构

```
app/
  wavl.py          # RIFF/wavl 严格校验、计划、流式展开渲染（纯标准库）
  metrics.py       # JSONL 指标 + /proc RSS 采样
  main.py          # FastAPI：/docs /health /files /convert/{name} /metrics
scripts/
  make_samples.py  # 生成全部样例与 manifest（256MiB 展开量来自 4 字节 slnt 计数）
  client_example.py# 标准库 Python 调用样例
  selfcheck.py     # 离线全量自检（34 项）
  run_trial.py     # 端到端试跑、TTFB/RSS/临时峰值测量、生成报告
  run_local.sh     # 无 Docker 时的等价启动
tests/test_wavl.py # unittest 快速测试
samples/input/     # 只读卷内容：2 个任务样例 + 3 个错误夹具 + manifest.json
reports/           # 试跑记录、measurements.json、MEASUREMENTS.md、客户端输出
work/              # 临时 WAV 落盘目录（请求结束即清理）
Dockerfile
docker-compose.yml
requirements.txt
```

## 交付状态与实测数字

见 [`DELIVERY.md`](DELIVERY.md)（做成了什么 / 测到了什么 / 待补）。
