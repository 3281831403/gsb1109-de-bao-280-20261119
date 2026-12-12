# MVT 独立格点回归（发布门禁）

一套**可独立运行**的 mapbox-vector-tile 发布回归。它不相信“自己编码、自己解码”的往返
结论，而是把真实序列化出的 Protobuf 瓦片交给一个**纯标准库手写的独立 wire 读口**重新解释，
逐层核对：

- 每个层的**绝对整数格点**（不是相对差值、不是往返后的输入坐标）；
- **纵轴方向**（MVT  wire 为 Y-down；库默认把 Y-up 输入反射一次 `wire_y = extent - round(y)`，
  `y_coord_down=True` 时不反射）；
- **半格与一次舍入误差上下的真实取样**（Python `round` 为半偶舍入；精确 `x.5` 与
  `±1e-9`、量化后落在 `k+0.5` 附近的真实世界坐标）；
- **保留的短线**（取整后仍是相邻不同格点，命令流逐字节核对）与**真实退化**
  （两点取整重合 → 本库约定整要素丢弃；wire 上零增量线由独立读口如实保留）；
- **只覆盖一个层的选项不得改变另一个层**（用相邻层序列化字节的 SHA-256 相等来证明）；
- 扩大大量不相干要素后，作为参照的**字节占用、重复测量计数、峰值**仍只由关键格点与
  关键层数约束；
- DE-280 发布场景：两个合法 Y 入口（规划侧 Y-up→本地整数 + 编码器默认反射；或规划侧
  预反射为 Y-down + `y_coord_down=True`）必须得到**逐字节相同**的 wire；错误的二次反射
  被定位为配置归属；相邻瓦片接缝顶点在粗/细两档共享同一全局格点；退化台账数值钉死。

失败时报告把问题定位到三类根因之一（外加两个套件内部类），并给出期望/实际、首个分歧位置、
原始 geometry hex、层契约与证据：

| 类别码 | 含义 |
|---|---|
| `ARTIFACT_COORD` | 真实出件字节的绝对坐标/轴向/命令流本身不符合契约 |
| `CONFIG_ATTRIBUTION` | 字节自洽但属于另一个 `y_coord_down`/`extents`/层归属；或单层选项串层 |
| `READBACK_INTERPRETATION` | 独立读口与 pb2 结构读口一致且格点正确，但产品解码器的解释不一致 |
| `HARNESS_READER` | 回归自带读口/金标/引擎自身有缺陷（由 pb2 交叉读口与手写线夹具捕获） |
| `ENVIRONMENT` | 依赖/解释器问题导致无法执行 |

> 设计原则：只有当独立 wire 格点已经通过时，产品解码器见证的分歧才记为
> `READBACK_INTERPRETATION`；若格点检查已失败，解码器对错误字节的正确反演只记为上下文
> INFO，避免把同一个故障误报成两个根因。

## 一键运行

```bash
# 方式 A：shell 入口（自动把仓库根加入 PYTHONPATH，可在任意 cwd 运行）
bash regression/run.sh
bash regression/run.sh --mutation-selftest   # 额外注入 5 个已知故障，验证套件有检出能力

# 方式 B：直接运行 CLI
python3 regression/run_regression.py
python3 regression/run_regression.py --filter twin
python3 regression/run_regression.py --json-out /tmp/mvt-report.json

# 方式 C：pytest（仓库根执行；`pytest .` 也会自动收集本目录）
python3 -m pytest regression/ -v
python3 -m pytest regression/test_regression.py regression/test_de280_scene.py -v
```

退出码：全部通过为 `0`；存在 FAIL 级发现或任一变异逃逸为 `1`。默认 JSON 报告写到
`artifacts/mvt-grid-regression-report.json`（不可写时退到当前目录），同时 stdout 打印
人读报告。

依赖：被测包的运行依赖（`shapely>=2`、`protobuf>=4`、`pyclipper>=1.3`），pytest 面需要
`pytest`。本套件的独立读口 `mvt_wire.py` **只用 Python 标准库**，不导入
`mapbox_vector_tile.decoder`，也不使用随包生成的 `vector_tile_pb2` 做坐标解释。

## 文件结构

| 文件 | 职责 |
|---|---|
| `mvt_wire.py` | 独立 Protobuf wire 读写：varint/zigzag、tile/layer/feature 字段遍历、几何命令流→绝对顶点；自带最小 TileBuilder（构造真实线格式退化夹具） |
| `oracle.py` | 独立契约金标：半偶舍入、`Contract.to_wire` 轴映射、量化运算顺序（与 `encoder.quantize` 一致的因子优先浮点顺序）、命令字金标、失配三分类 |
| `cases.py` | 10 个声明式场景：半格矩阵×两轴约定、7/8 双层层、量化半格真实取样、边缘轴向、4 个短线/退化场景、手写零增量线 |
| `de280_scene.py` | DE-280 规范场景：粗 z1/E256(K=4) 与细 z2/E1024(K=32)、双入口收敛、双反射归类、接缝全局格点 `(256,320)`/`(2048,2560)`、退化面积台账 |
| `engine.py` | 执行器：真实编码 → 独立读口 → pb2 结构交叉读口 → 产品解码器三读口见证；隔离/噪声锚点/反向对比四个专项 |
| `mutation.py` | 5 个进程内故障注入（不改源码）及检出矩阵 |
| `report.py` | `Finding/CaseResult` 模型、JSON 报告与文本分诊报告 |
| `run_regression.py` | CLI 入口（`--filter/--json-out/--mutation-selftest/--quiet`） |
| `test_regression.py` | 细粒度 pytest 断言 + 全绿门禁 |
| `test_de280_scene.py` | DE-280 场景细粒度测试 |
| `test_mutation_detection.py` | 每个注入故障都必须被检出，且补丁后全量门禁恢复绿色 |
| `requirements.txt` / `run.sh` | 依赖说明与一键脚本 |

## 检查矩阵（当前 14 个引擎用例组；`regression/` 下 26 条 pytest，另在 `tests/` 有一条桥接门禁，仓库全量 122 条全部通过）

| 用例组 | 关键钉死值/不变量 | 对应题面条款 |
|---|---|---|
| `half-grid-matrix-yup` | 21 个真实样本；`round(0.5)=0, 2.5=2, 3.5=4`（半偶），`±1e-9` 邻点分别落两侧；默认 `wire_y=4096-snap` | 半格 + 一次舍入误差上下真实取样；绝对格点 |
| `half-grid-matrix-ydown` | 同批样本 `y_coord_down=True` 时 `wire_y=snap`，命令字逐字核对 | 轴向约定各自符合 |
| `twin-7-8-same-world-halfgrid` | 同一 8 点半格世界条带，`extent=7/8` 两层：7 层 wire Y `[7,5,5,3,3,1,1,-1]`，8 层 `[8,6,6,4,4,2,2,0]`；半格哨兵在 `0.5/2.5/4.5/6.5` 相差恰一格 | 相同世界坐标两层、七档/八档、反向配置落错 |
| `quantized-half-grid-real-samples` | 真实世界坐标经 `quantize_bounds(0,0,10,10)`；`2048.5` 半 tie 落偶数 2048，`-1e-7` 同侧、`+1e-7` 落 2049（wire Y 2047） | 端到端真实取样而非整数直通 |
| `axis-edge-orientation-both-conventions` | Y-up 量化：世界 `(0,0)→wire(0,4096)`、`(10,10)→(4096,0)`；Y-down：`(0,0)→(0,0)`、`(0,4096)→(0,4096)` | 纵轴方向绝对核对 |
| `short-line-retained-distinct-grid` | `(100.4,200.4)→(100.6,200.6)` 取整为 `(100,200)/(101,201)`；raw 字节 `09 c801 9003 0a 02 02` | 保留的短线 |
| `short-line-true-degeneracy-dropped` | `(100.4,200.4)/(100.49,200.49)` 同格 `(100,200)` → 层内 0 feature，产品解码器同样为 0 | 真实退化约定（旧报告误称两点不同） |
| `quantized-short-world-line-retained` | 世界线长 0.02：`(0,0)→(0,4096)`、`(0.02,0.02)→(8,4088)`，命令字 `[9,0,8192,10,16,15]` | 极短线在细网格保留 |
| `quantized-micro-line-true-degeneracy` | 步长 0.001 → 缩放 0.4096 取整 0 → 整要素丢弃 | 真实退化 |
| `handbuilt-wire-zero-delta-duplicate` | 独立写口构造 `MoveTo(5,5)+LineTo(0,0)`；读口得到两个相等顶点、重复计数 `{(5,5):2}`；pb2 与产品解码器三方一致 | 独立 Protobuf 读口；真实退化不被解释成两点不同 |
| `per-layer-option-isolation` | 仅给 `iso_a` 设 `y_coord_down`：`iso_b` 层 raw SHA 不变；仅给 `iso_b` 设 `extents=8`/`y_coord_down`：`iso_a` raw SHA 不变；被改层自身格点正确（如 `(7,9)→(7,-1)` for E8 默认翻转） | 单层选项不串层；配置归属 |
| `noise-expansion-metric-anchors` | 关键 2 层 24 个关键点；关键几何命令字节 **72**（=金标公式长度）；重复单元 `(4,5)/(4,6)` 各测 **4** 次；峰值按层 `{twin7:7,twin8:8}`、关键层数 **2**；基线 706B → 扩 16 诱饵层×48 要素+层内噪声后 29532B；4 次重编码字节一致；含诱饵的全瓦峰值 4096 仅另行报告、不作参照 | 不相干要素扩大后参照指标仍受关键格点/层数约束；重复测量与峰值 |
| `reverse-configuration-contrast` | 旧反向（半上取整、不翻轴）模型对 7/8 个半格探针恰好给出等级 `1..7`/`1..8`；正确 wire 与反向模型在舍入哨兵 `[0,2,4,6]`、轴向哨兵 `[0,1,2,5,6,7]` 分叉；matched 往返只恢复输入 snaps `[0,2,2,4,4,6,6,8]`（恒等盲区） | 解释“往返看不出双反射两次” |
| `de280-publish-cross-entry-seam` | 规范场景：两入口 coast 环几何 raw 逐字节相同；双反射路径退化为 Y-up 本表且被归类 `CONFIG_ATTRIBUTION`；粗/细接缝全局格点两邻瓦均为 `(256,320)`/`(2048,2560)`；台账：粗档 lake/sliver/zero 面积 0，细档 lake=512、sliver=2304、pin=8192，zero 两档皆 0 | 题面 DE-280 全部主线 |

每个场景还会自动通过随包 `vector_tile_pb2` 对**原始字段**（name/extent/version/tags/
type/geometry 命令字/键值字典）做第二读口交叉核对；任何不一致记 `HARNESS_READER`。

## 变异自检（证明回归不是同义反复）

`python3 regression/run_regression.py --mutation-selftest` 或
`pytest regression/test_mutation_detection.py` 在进程内临时注入故障（不改源码），
当前 5 个突变全部被检出：

1. `M1-axis-reflection-removed`：编码入口去掉 Y 反射 → 绝对格点/命令流/见证全部失败；
2. `M2-axis-reflection-doubled`：反射两次自抵消 → 同上，并被分诊为反向轴配置；
3. `M3-rounding-half-up`：半格 tie 改半上取整 → 恰在 `0.5/2.5/4.5/6.5` 哨兵一格错位，
   主类 `ARTIFACT_COORD`；
4. `M4-per-layer-extent-misattribution`：层 `extents=7/8` 被全局 4096 覆盖 →
   `layer-extent` 与隔离检查报 `CONFIG_ATTRIBUTION`；
5. `M5-collapsed-line-retained`：坍缩短线被改成保留的 MoveTo 要素 →
   `feature-count` 报 `ARTIFACT_COORD`。

## 关键约定（金标依据）

- MVT 几何命令：命令字低 3 位为命令（MoveTo=1/LineTo=2/ClosePath=7），高 5 位为重复数；
  参数为 zig-zag 有符号 delta，游标初值 `(0,0)`；`geometry` 字段为 packed varint 流。
- 本库舍入是 Python `round`（半偶，作用于二进制 float）；发布规划侧若用半上 snap，
  必须在进入编码器前完成整数化——本套件的 DE-280 台账按该分工钉值，而半格矩阵直接对
  库的 float 舍入规则钉值。
- 默认 `y_coord_down=False` 的输入帧是 Y-up 网格（`quantize_bounds` 也按 miny→0、
  maxy→extent 的 Y-up 映射），wire 为 MVT Y-down；`y_coord_down=True` 表示输入已是
  Y-down，编码器不翻轴。两条合法入口路径对同一物理点必须收敛到同一 wire。
- 线要素在 `encode_arc` 中跳过取整后零 delta 的后继点；若全部点重合则不产生几何，
  `add_feature` 丢弃该要素（上游 `tests/test_encoder.py::test_too_small_linestring`
  同样锁定此约定）。多边形环的零面积处理属于发布侧/可选策略，本回归在 wire 层用独立
  面积计算给出台账，不依赖被测包的任何新增选项。

## 在 CI 中使用

```yaml
- run: pip install -e . pytest
- run: bash regression/run.sh --mutation-selftest
  # 产物：artifacts/mvt-grid-regression-report.json（含 summary.failures_by_class）
```

JSON 报告结构：`summary`（cases/passed/failed/exit_code/failures_by_class）、
`triage_legend`、`environment`、`cases[].findings[]`（`klass/check/message/expected/actual/
evidence/hint`）与 `cases[].observations`（独立读口汇总、指标、台账、接缝、对比表）。

## 新增场景

在 `cases.py` 增加一个 `Scenario`（声明层载荷、`per_layer_options`、带字面金标的
`LayerExpectation`），或在 `engine.py` 增加一个返回 `CaseResult` 的专项并加入
`run_all()`；CLI 与 pytest 门禁会自动覆盖。若新场景需要独立 wire 构造，使用
`mvt_wire.TileBuilder`；若需要新的根因类别，扩展 `report.Class` 并在分诊逻辑中给出
可操作 hint。
