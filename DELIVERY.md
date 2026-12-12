# DE-280 本地瓦片发布与逐项复核交付说明

任务：离线地图在投影接缝边生成两张粗分辨率瓦片；同一海岸跨两个网格，小洞在粗网格
塌成线、邻片解码后出现两像素紫色缝；只剩线的细岛被误收为有效要素；客户端同时支持
两种纵轴；需要一个本地发布入口，用**独立读取端**和**真实渲染**逐项复核，并核查交错
生成/重载、相邻两级、以及不碰共享边界的源面放大时的耗时/峰值/重发布范围。

本仓库在原 `mapbox_vector_tile`（ee72295 快照）之上新增 `publishkit/` 工作台、
`tools/` 入口与测试，并对编码库做了一处向后兼容的退化处理加固。所有结论都由
一条命令复现：

```bash
python3 -m pip install -r requirements.txt   # 本机已装好时可跳过
python3 -m pytest tests/ -q                    # 106 passed（原 95 + 新增 11）
python3 -m publishkit.cli verify              # 14/14 clause checks passed，退出码 0
```

也可以用包装入口：`python3 tools/mvt_publish.py verify`，或公开 bench 面
`python3 tools/bench.py verify|fate|samples`。

## 产物位置（`artifacts/mvt280/`）

- `verification_report.json`：14 项子句检查的机器可读结果（每项含 `passed` 与
  `detail` 数值证据），末尾 `all_passed=true`。
- `short/store/<yup|ydown>/<z>/<x>/<y>.pbf` + `manifest.json`：短样主店，
  z=1（extent 256，粗）与 z=2（extent 1024，细）两级、两种纵轴，共 40 个瓦片。
- `short/store_interleaved/`：按“纵轴×级别”流轮转交错生成的同内容店（20 片）。
- `short/store_legacy/`：未加固的朴素对照路径（源空间裁剪 + 每片独立 quantize、
  关闭退化过滤），用于复现题目里的故障类。
- `renders/`：Pillow 真实光栅化 PNG。
  - `source_grid_z1.png`：源数据叠在 z1 网格/接缝上的“原可用网格”对照图；
  - `seam_fixed_z1.png` / `seam_fixed_z1_marked.png`：固定管线两张接缝片拼回
    同一图面（干净版/带接缝线版），接缝带紫色像素 = 0；
  - `seam_legacy_z1.png`：对照路径，可见塌成红线的湖洞、两条线岛；
  - `seam_fault_injected_2px.png`：在干净图上注入两列紫色缝，校验像素指标
    能定量测出 2 px（检测器校准）；
  - `mosaic_z1.png`（带 source_id 标注）、`mosaic_z2.png`。
- `source/short_sample.geojson`：确定性短样源图。
- `perf/store/`、`perf/store_full_v2/`、`perf/incremental_report.json`：
  16×16 面格网的全量基线、放大细化后的全量对照与增量重发布计量。

## 题目子句 → 检查/代码/证据对照

| 题目要点 | 检查 ID（report 中） | 实现位置 | 关键证据 |
|---|---|---|---|
| 本地发布入口，可独立读取+真实渲染逐项复核 | `cli_entry`、`independent_wire_reader` | `publishkit/cli.py`、`publisher.py`、`wire.py`、`independent_reader.py`、`render.py` | CLI `--help` 退出 0；自研 protobuf wire 解析器对全部瓦片与 `vector_tile_pb2` 的 type/tags/geometry 逐字一致；PNG 由独立读取结果光栅化 |
| 两种纵轴回到同一图面 | `dual_y_same_plane` | `grid.py`、`reconcile.py`、`independent_reader.ring_global_points` | yup/ydown 两店归一化到同一全局 Y-up 网格后环集合一致；与库 `decode`（分别用 `y_coord_down=False/True`）逐环一致；本规划下两店逐字节相同 |
| 原岛/内环/边界的来源关系、岛与隧洞身份 | `topology_fate_table`、`horizontal_edge_exact` | `fixtures.py`、`publisher.py`（RingRecord 溯源）、`reconcile.py` | 左接缝片 `(1,0,1)` 仅含 `coast-main`+`island-pin`；右接缝片 `(1,1,1)` 仅含 `coast-main`；z2 `(2,1,2)` 海岸有外环+湖洞且坐标与源 snapped 环集合相等 |
| 真正退化的局部（洞塌线） vs 整项除去（线岛/零面积源物） | `topology_fate_table`、`legacy_baseline_contrast` | `publisher._plan_fixed_feature`、`mapbox_vector_tile/degenerate.py` | `coast:lake-small` 在 z1 整数网格面积为 0 → 仅丢该内环（manifest `dropped_rings`），海岸保留；`island-sliver` z1 整项除去、z2 保留；`island-zero`（源面积 0）在所有级别/纵轴均不出现；固定店零面积环数=0。对照店保留 2 个零面积多边形环，且 `island-zero` 被裁剪成 `LineString` 类型特征（题目所述“误收为有效要素”） |
| 接缝两网格、两像素紫色缝 | `seam_continuity_pixels`、`seam_detector_selftest`、`horizontal_edge_exact` | `grid.TileScheme`（共享全局整数网格）、`render.seam_purple_metrics` | 共享缝点 `(256,192)` 在左右两片的海岸环边上都存在；水平岸线全局区间 [192,320]@y=192 被读取端与库解码同时完整覆盖；固定拼片接缝带 5 列×89 行紫色像素=0；注入 2 px 紫缝后指标精确报出列 {256,257}、宽度 2 |
| 边缘重叠与空白对账 | `overlap_and_blank_reconciliation` | `grid.TileScheme.tile_grid_rect/tiles_intersecting_bounds`、manifest `blank_reason` | z1 空白片恰为 `(1,0,0),(1,1,0)`，原因 `no_source_intersection`；z2 空白 8 片与独立范围计算的源空白集合相等；重叠带（默认 0.5 源单位）内缝几何全局一致 |
| 短样四要素：水平边、孔旁独立小岛、仅零面积源物、相邻高低两级 | `horizontal_edge_exact`、`topology_fate_table`、`adjacent_zoom_levels` | `fixtures.build_short_sample` | 水平边 `COAST_OUTER` 的 `(16,-16)→(-16,-16)`；`island-pin` 与湖簇相邻且身份独立；`island-zero` 共线环；z1/z2 身份矩阵见 report `identity_table` |
| 交错生成与重新加载可对照 | `interleaved_generation_reload` | `publisher.publish_matrix(order="interleaved")` | 交错店 20 片与顺序店逐字节相同；从磁盘经独立读取端重载后的全局环清单相等 |
| 放大不碰共享边界的源面：耗时/峰值/重发布范围按影响面积与实际面数核查 | `incremental_scope_and_metrics` | `incremental.py`、`metrics.py` | 16×16 面格网中 interior face `face-06-06`（bounds [-12,-6]²，面积 36）细化为 4 个 3×3 子面；独立范围计算期望且实际重发布仅 `yup/2/1/2.pbf` 一片，其余 15 片 sha256 不变，目标片与全量 v2 发布字节相同；源空间独立计数该片相交 39 个面，与读取端特征数 39 一致；记录 `elapsed_s`、`tracemalloc_peak_kb`、`process_maxrss_kb` 及与全量发布的时间比（约 3%） |

## 新增/修改文件

- `publishkit/`：`wire.py`（纯 stdlib 的 MVT wire 解析）、`independent_reader.py`
  （独立命令流/环面积读取端）、`grid.py`（金字塔与共享全局网格/双轴归一）、
  `model.py`、`fixtures.py`（确定性短样+面格网）、`publisher.py`
  （固定/对照两条发布路径、manifest、增量重写）、`render.py`（Pillow 真实渲染与
  像素指标）、`reconcile.py`（环匹配/区间覆盖/跨读取端对账）、`metrics.py`、
  `incremental.py`、`verify.py`（14 项检查编排与报告）、`cli.py`、`__main__.py`。
- `mapbox_vector_tile/degenerate.py`（新）：整数网格环面积分类与
  “零面积外环整项移除 / 零面积内环局部移除”。
- `mapbox_vector_tile/utils.py`、`encoder.py`：新增编码选项
  `drop_degenerate_polygons`（默认 `True`；置 `False` 可还原旧的原始流行为，
  供对照与回归）。原有 95 个测试全部保持通过（其中 options 精确字典测试同步
  增加新键）。
- `tests/test_degenerate.py`、`tests/test_publishkit.py`：11 个新测试，
  含端到端 `run_verification(..., run_incremental=False)`。
- `tools/mvt_publish.py`（可执行包装）、`tools/bench.py`（确定性生成器与
  `EXPECTED_FATE_TABLE`/`reference_fate_table` 独立预言）、`requirements.txt`。

## 设计要点（为什么这样能消缝）

1. 所有瓦片先把源点映射到**同一个全局整数网格**（每级 `2^z*extent` 见方），
   裁剪、取整、环面积判定都在全局坐标完成，再减去各自瓦片原点。接缝两侧的同一
   物理点因此在左片是局部 `E`、右片是局部 `0`，取整结果同源同值。
2. 退化判定基于**写入整数网格后的原始环有向面积**，而不是最终 GeoJSON 面积或
   环数（环数不是判据——对照样例里两条环的瓦片照样丢湖）。
3. 两种纵轴不是两套几何：规范面统一为 Y-up；yup 走库默认翻转，ydown 先反射成
   Y-down 再以 `y_coord_down=True` 编码，二者落到同一 wire；对账时各自归一回
   全局 Y-up。
4. 验证不依赖被测库的 decoder 作为唯一读取端：自研 wire+命令读取端、protobuf
   schema 解析、库 decoder、Pillow 光栅化四方互证；渲染图同时服务人工逐项复核。

## 环境备注

- 开发/验证使用系统 Python 3.12（已具备 shapely 2.2、protobuf 7、Pillow 11、
  pytest 9，并用 `pip install --user pyclipper` 补齐 `pyclipper` 1.4）；
  仓库内另有 `.venv`（已被 `.gitignore` 与交付拷贝忽略）。
- 无网络/无外部地图服务依赖；不使用 pyproj（样例是确定性局部平面，接缝即 X=0
  的网格边界，等价于投影接缝两侧的邻片关系）。
