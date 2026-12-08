# wavl 转制试跑记录（run_trial 自动生成）

- 目标服务：`http://127.0.0.1:8000`
- 试跑时长：2.14 s
- 检查结果：12/12 通过

## 合法版（256 MiB 展开 PCM）关键指标

| 指标 | 数值 |
| --- | --- |
| WAV 首字节等待（客户端收到首个 body 字节） | 397.71 ms |
| 响应头等待 TTFB(headers) | 395.43 ms |
| 服务端处理+落临时文件耗时（metrics duration_ms） | 391.7 ms |
| 客户端总下载耗时 | 1145.6 ms |
| 下载吞吐 | 223.46 MiB/s |
| 输出 WAV 字节数 | 268435500（44 + 256 MiB = 268,435,500） |
| 输出 SHA-256 | `2530eb4877b993c1c0409b41fd0cbbecfcba87c8dd2bdacb98c912e61aa9ab57` |
| 临时文件峰值占用（宿主轮询） | 268435500 字节 （256.0 MiB） |
| 服务自报临时文件峰值 | 268435500 字节 |
| 服务进程 RSS 峰值（宿主 /proc 采样） | 48.14 MiB |
| 服务进程 VmHWM（累计峰值） | 48.14 MiB |
| 每请求采样 RSS 峰值最大 | 48.15 MiB |
| RSS 上限 | 128 MiB |

## 错误样例返回偏移

| 文件 | HTTP | code | offset | 期望 |
| --- | --- | --- | --- | --- |
| tail_truncated.wav | 400 | TRUNCATED | 96 | TRUNCATED@96 |
| error_oob.wav | 400 | OUT_OF_BOUNDS | 48 | OUT_OF_BOUNDS@manifest |
| error_padding.wav | 400 | MISSING_PADDING | 49 | MISSING_PADDING@manifest |
| error_trunc.wav | 400 | CHUNK_HEADER_TRUNCATED | 36 | CHUNK_HEADER_TRUNCATED@manifest |
| does_not_exist.wav | 404 | FILE_NOT_FOUND | 0 | FILE_NOT_FOUND@0 |

## 全部检查

- ✅ /openapi.json 200 且含 /convert/{filename} — status=200 paths=['/convert/{filename}', '/files', '/health', '/metrics']
- ✅ /docs 返回 Swagger UI — status=200 bytes=1007
- ✅ /files 列出全部 5 个样例 — names=['error_oob.wav', 'error_padding.wav', 'error_trunc.wav', 'manifest.json', 'tail_truncated.wav', 'valid_long_silence.wav']
- ✅ 合法版转制：200/大小/SHA-256/WAV 参数/Content-Type 全部正确 — size=268435500 sha=ok
- ✅ 尾部截断版返回 400 且 code/offset 正确 — status=400 code=TRUNCATED offset=96 期望 TRUNCATED@96 msg=RIFF 声明容器结束于偏移 98，但文件仅 96 字节（尾部截断或声明越界）
- ✅ 截断错误后再次转制合法版成功（接口无状态、可连续服务） — status=200 ttfb=226.58 ms
- ✅ 两次合法转制输出 SHA-256 相同（确定性）
- ✅ error_oob.wav → OUT_OF_BOUNDS @ 48 — status=400 code=OUT_OF_BOUNDS offset=48 msg=LIST/wavl 内块 'data'（块头偏移 48，声明结束 156）超出 LIST 载荷结束 72
- ✅ error_padding.wav → MISSING_PADDING @ 49 — status=400 code=MISSING_PADDING offset=49 msg=顶层块 'JUNK' 长度 5 为奇数，偏移 49 处缺少 1 字节 word 对齐填充
- ✅ error_trunc.wav → CHUNK_HEADER_TRUNCATED @ 36 — status=400 code=CHUNK_HEADER_TRUNCATED offset=36 msg=顶层块头在偏移 36 处不完整：容器内只剩 5 字节（块头需 8 字节）
- ✅ 不存在文件返回 404 FILE_NOT_FOUND — status=404 code=FILE_NOT_FOUND
- ✅ 服务进程峰值 RSS ≤ 128 MiB（宿主采样 + /proc VmHWM 交叉验证） — host_peak=48.1 MiB, vmHWM=48.1 MiB
