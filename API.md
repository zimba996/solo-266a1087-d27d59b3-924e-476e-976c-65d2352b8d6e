# HTTP API 参考

基础地址默认 `http://localhost:8080`。所有请求/响应体除文件与镜像字节流外均为
UTF-8 JSON。文件路径使用 `/` 分隔的路径分量，**同时支持纯 8.3 与 VFAT 长名
（LFN，目录项属性 `0x0F`）**：

- 路径中的百分号编码会先按 UTF-8 解码（例如 `My%20Long%20File.TXT`）；
- 每个分量按**忽略大小写**的方式同时匹配长名（保留原始大小写）与 8.3 短名
  （含 `MYLON~1.TXT` 这类唯一别名），因此 `my long file.txt`、
  `My Long File.TXT`、`MYLON~1.TXT` 都指向同一项；
- 纯大写且恰好合法的 8.3 新名（如 `NEW.BIN`、`NESTED`）只写一个短槽；
- 其余合法名（≤255 个 UTF-16 码元，不含 `" * / : < > ? \ |` 与控制字符，
  不得以 `.` 或空格结尾）写入逆序 UTF-16LE `0x0F` 链，并配一个目录内唯一的
  8.3 短名；混合大小写但可折叠为 8.3 的名字（如 `Readme.TXT`）使用折叠后的
  `README.TXT` 作为短名，LFN 只负责保留大小写。

## 错误模型

校验类失败返回 HTTP `422 Unprocessable Entity`；不存在返回 `404`；冲突返回
`409`；请求格式错误返回 `400`。错误体：

```json
{ "error": "<machine_code>", "detail": "<human message>",
  "offset": 1234, "cluster": 7 }
```

`offset` 是相对镜像起点的绝对字节偏移，`cluster` 是数据区逻辑簇号（从 2 起）。
二者至少出现一个。错误码：

| code | 触发条件 |
| --- | --- |
| `invalid_signature` | 引导扇区 0xAA55 签名或跳转指令非法 |
| `invalid_bpb` | BPB 字段非法（扇区大小、簇大小、FAT 数、介质描述符等） |
| `truncated_image` | 实际字节数小于 BPB 描述的镜像大小 |
| `fat_mismatch` | 双 FAT 内容不一致 |
| `bad_cluster_chain` | 簇链成环、链中出现空闲/保留值、FAT 头两个保留项非法 |
| `directory_cycle` | 同一目录簇可从两个父项到达（目录图成环） |
| `bad_cluster_reference` | 簇号越界、链入坏簇标记 0xFFF7 |
| `cross_linked_cluster` | 两个目录项的链共用同一簇 |
| `orphan_cluster` | 存在非空闲 FAT 项但无任何目录项引用 |
| `bad_directory_entry` | LFN 链孤儿/断序、序号或 `0x40` Leader 标志错、LFN Type（偏移 12）非 0、保留字段非 0、短名校验和不符、坏 UTF-16/孤立代理或填充非 `0xFFFF`、长名含禁用符或尾点/尾空格、同目录长短名重名、重复名、缺 `.`/`..`、`.`/`..` 错指、短项高首簇字非 0 等（LFN 类错误均带槽偏移） |
| `length_cluster_mismatch` | 文件大小所需簇数与实际链长不符 |
| `allocation_failed` | 空闲总量或连续段不足、根目录槽满 |
| `not_found` / `conflict` / `invalid_name` | 路径不存在、同名冲突、路径或 VFAT 命名问题（写入非法长名返回 `invalid_name`，HTTP 422） |

坏盘导入时**只写临时文件**，校验失败即删除，已存在的同名盘保持不变，服务继续
服务后续请求。

---

## 端点

### GET /health
`200 {"status":"ok"}`

### GET /disks
```json
{ "disks": [ { "name": "frag", "size": 8388608, "modified": 1796855515 } ] }
```

### POST /disks/{name}/import[?overwrite=1]
- 请求体：原始镜像字节，需带 `Content-Length`。
- `name`：1–63 字符，字母数字开头，仅含字母数字、`.`、`_`、`-`，不含 `.img`。
- 先流式落临时文件 → 全量校验 → 原子替换。成功 `201`：
```json
{ "name": "frag", "size": 8388608,
  "stats": { "total_clusters": 8143, "free_clusters": 8097,
    "used_clusters": 46, "bad_clusters": 0,
    "largest_contiguous_free": 850, "bytes_per_cluster": 1024 } }
```

### GET /disks/{name}
返回几何（扇区/簇大小、FAT 扇区数、根目录项数、介质描述符等）与簇统计。

### GET /disks/{name}/stats
```json
{ "total_clusters": 8143, "free_clusters": 8097, "used_clusters": 46,
  "bad_clusters": 0, "largest_contiguous_free": 850,
  "bytes_per_cluster": 1024 }
```

### GET /disks/{name}/tree
```json
{ "name": "/", "type": "directory", "children": [
  { "name": "REAL1.TXT", "short_name": "REAL1.TXT", "type": "file",
    "first_cluster": 5, "size": 3209 },
  { "name": "My Long Document.TXT", "short_name": "MYLONG~1.TXT",
    "type": "file", "first_cluster": 9, "size": 4096 },
  { "name": "SUBDIR", "short_name": "SUBDIR", "type": "directory",
    "first_cluster": 20,
    "children": [ {"name":"INSIDE.TXT","short_name":"INSIDE.TXT",
                   "type":"file","first_cluster":21,
                   "size": 4151} ] } ] }
```
`name` 对 VFAT 长名保留原始大小写；`short_name` 是配套的 8.3 短名（纯 8.3
项与 `name` 相同）。两类名字都可直接用于 `/files/{path}` 与
`/directories/{path}`（路径需 percent-encode，例如空格写作 `%20`）。

### GET /disks/{name}/sha256
流式计算整盘摘要：`200 {"name":"frag","size":8388608,"sha256":"…"}`

### GET /disks/{name}/export
流式返回完整镜像（`application/octet-stream`）。整个导出期间持有该盘读锁，
并发导出看到同一盘面；与写操作互斥。

### POST /disks/{name}/compact
把全部已分配簇在线搬移到数据区连续前缀。返回前后统计：
```json
{ "before": {"largest_contiguous_free": 850, "free_clusters": 8097, "...": "..."},
  "after":  {"largest_contiguous_free": 8097, "free_clusters": 8097, "...": "..."} }
```
所有文件内容与 SHA-256 不变；双 FAT、首簇、子目录 `.`/`..` 同步更新。

### POST /disks/{name}/directories/{path}
创建子目录，自动写入正确的 `.`（指向自身）与 `..`（指向父目录，根为 0）。
路径分量同样支持 VFAT 长名（规则与写文件一致）。
`201 {"path":"/NEWDIR","first_cluster":48}`

### GET /disks/{name}/files/{path}[?sha256=1]
流式返回文件字节，`Content-Length` 为文件精确长度。路径经 URL 解码后按
忽略大小写匹配长名或短名。加 `sha256=1` 时在字节流末尾追加一行
`# sha256=<hex>` 摘要（不缓冲整个文件）。

### POST /disks/{name}/files/{path}[?contiguous=1]
- 请求体即文件字节，需带 `Content-Length`。
- 新名按顶部 VFAT 规则落盘：纯大写 8.3 只写短槽；其余合法名写逆序
  UTF-16LE `0x0F` 链与目录内唯一短名。
- 目标目录若槽位零散（删槽 `0xE5` 与空槽合计够容纳新组），先把存活槽
  紧缩为稠密前缀再写入；单簇子目录槽位不足时追加目录簇，紧缩后空出的
  尾簇立即回收。
- 覆盖已存在文件（无论用长名还是短名定位）时**保留原长名、短名与 LFN
  链**，只刷新簇链、大小与时间戳；先释放其旧簇。
- 当「计入覆写释放的旧簇、目录扩/缩簇之后的净空闲」足够但数据连续段
  不足，且 `contiguous=1` 时，自动在线搬移既有簇腾出连续段。
- 不带 `contiguous=1` 时允许使用非连续空闲簇。
```json
{ "name": "My Long Document.TXT", "short_name": "MYLONG~1.TXT",
  "first_cluster": 48, "size": 1228800,
  "clusters": 1200, "contiguous": true, "lfn": true,
  "stats": { "...": "写入后的最新簇统计" } }
```

### DELETE /disks/{name}/files/{path}
删除文件或空目录（非空目录返回 `bad_directory_entry`），释放整条簇链，并把
8.3 短槽**及其全部关联 `0x0F` 长名槽**的首字节标为 `0xE5`。未涉及的条目
短名与槽位不变。返回删除后的簇统计。

### DELETE /disks/{name}
从持久卷删除整盘。

---

## 并发与一致性

- 每盘独立一把写优先读写锁：读/导出可并发，写互斥且优先于新到的读。
- 所有写事务走同卷临时文件，`fsync` 后 `os.replace` 原子发布；强停只可能留下
  临时文件，下次启动清理，发布盘始终完整可校验。
- 导入与导出都按 64 KiB 块流式处理，请求再大也不会把整盘载入内存。

## 随仓库发布的 VFAT 样本

`samples/` 除原有 2 个合法盘与 13 个结构坏盘外，还包含：

| 样本 | 说明 |
| --- | --- |
| `valid-vfat.img` | 合法 VFAT/FAT16 盘：保留大小写的长名、空格、多点扩展名、UTF-16 中文、255 码元最大长名（20 个 LFN 槽）、混合大小写 8.3 变体与 LFN 子目录 |
| `valid-vfat-scattered.img` | 合法盘，含一个占满单簇（32 槽）且散布 11 个 `0xE5` 删槽的 `CHURN` 子目录与 4 组 LFN 链；向其中写长名会触发目录紧缩 |
| `bad-14-lfn-orphan.img` | 存活 `0x0F` 链的短项被删（孤儿 LFN） |
| `bad-15-lfn-order.img` | LFN 序号/Leader 标志断序 |
| `bad-16-lfn-checksum.img` | LFN 与 11 字节短名的校验和不符 |
| `bad-17-lfn-type.img` | LFN Type 字段（偏移 12）非 0 |
| `bad-18-lfn-bad-utf16.img` | UTF-16 含孤立高代理 |
| `bad-19-lfn-padding.img` | NUL 终止符后的填充不是 `0xFFFF` |
| `bad-20-lfn-illegal-char.img` | 长名含禁用字符 `"` |
| `bad-21-lfn-trailing-dot.img` | 长名以点结尾 |
| `bad-22-lfn-duplicate.img` | 同目录长名与既有 8.3 名大小写不敏感重名 |
| `bad-23-lfn-firstcluster.img` | LFN 配套短项首簇越界（错误带 `cluster`） |
| `bad-24-lfn-trailing-space.img` | 长名以空格结尾 |

所有畸形样本导入均返回 `422` 且错误体带 `offset` 或 `cluster`，已存在的同名盘
保持不变。`scripts/make_samples.py samples` 会确定性地重建全部 28 个镜像与
`manifest.json`（含每个样本的错误码与位置）。

## curl 示例

```bash
# 导入
curl -X POST --data-binary @samples/valid-fragmented.img \
  http://localhost:8080/disks/frag/import

# 查统计与文件树
curl http://localhost:8080/disks/frag/stats
curl http://localhost:8080/disks/frag/tree

# 要求连续簇写入（必要时在线重排）
curl -X POST --data-binary @big.bin \
  "http://localhost:8080/disks/frag/files/BIG.DAT?contiguous=1"

# 读、删、导出、重导入
curl http://localhost:8080/disks/frag/files/REAL1.TXT -o real1.bin
curl -X DELETE http://localhost:8080/disks/frag/files/REAL1.TXT
curl http://localhost:8080/disks/frag/export -o copy.img
curl -X POST --data-binary @copy.img \
  http://localhost:8080/disks/copy/import

# VFAT 长名：导入带 0x0F 链的样本，按长名（URL 编码）或短名读取
curl -X POST --data-binary @samples/valid-vfat.img \
  http://localhost:8080/disks/vfat/import
curl "http://localhost:8080/disks/vfat/tree"
curl "http://localhost:8080/disks/vfat/files/Welcome%20To%20VFAT.txt" -o w.bin
curl "http://localhost:8080/disks/vfat/files/WELCOM~1.TXT" -o w2.bin

# 向删槽零散的满单簇子目录写长名（服务自动紧缩目录槽）
curl -X POST --data-binary @long.bin \
  "http://localhost:8080/disks/scatter/files/CHURN/My%20New%20Long%20Name.dat"
```
