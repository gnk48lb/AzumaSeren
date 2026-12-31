# S2-2 S2-1 实测修复：地点解析、链接放行、短资料整篇、画图字体

仓库 `gnk48lb/AzumaSeren`，基线 `a70532a`。开工前读 `AGENTS.md`、`docs/phoenix-contract.md` §21（已到 v2.0）。两个提交：提交一做第 1–5 项，提交二做第 6 项（要重建沙箱镜像，单独放）。不用先交计划，拿不准的按本卡做并在汇报里说明。

## 背景（S2-1 实测日志，2026-12-31）

耗时都在 1 分钟内，次数除 W04、W05 外达标，但有几处结果是错的：

- 高德地理编码把“外滩”（上海）定到浦东一侧（`121.497253,31.238235`），POI 搜索给的是浦西（`121.492127,31.233516`）。虹桥→外滩让用户在陆家嘴下车，以“外滩”为中心搜餐厅搜出来的是陆家嘴。
- 链接放行把用户链接末尾的 `/` 当成“还没写完”。用户发 `https://example.com/`，两次读取都被拒，改走了网络搜索。
- 茶叶蛋整篇只有几百字，`rag` 取前 3 段时漏了“计算”段，回复说资料里没有用量。
- 画图任务的沙箱里 matplotlib 3.10 只认 `.ttc` 的第一个字面（日文），简体字体名找不到；一次画柱状图 24 次模型调用，其中约 5 次在自己抽字体，其余多是反复读图调版面。

## 1. 地点解析（`app/tools/amap/composite.py`：`plan_route` 起终点、`search_places` 的 `near`）

- 坐标：不变。
- 门牌地址（匹配 `(路|街|道|巷|弄|里|村|段)\s*\d+\s*(号|弄)`）：走地理编码，不变。
- 其余（地标、车站、商户、区域名）：先调 `/v3/place/text`（`keywords`；给了城市就带 `city` 和 `citylimit=true`；`offset=10`、`extensions=all`），只看有 `location` 的结果。
  - “同名”：POI 名去掉末尾括号部分后等于输入。有同名的取第一个同名，否则取第一条。
  - 没给城市时，挑选范围（有同名就是全部同名，否则前 5 条）跨两个以上 `cityname` → `ambiguous_place`，`candidates` 写“城市 名称”，最多 4 个。
  - 结果为空：没给城市且高德返回了 `suggestion.cities` → `ambiguous_place`；否则退回地理编码。请求失败也退回地理编码，记 WARNING。
- `city`、`citycode`、`adcode` 取 POI 的 `cityname`、`citycode`、`adcode`。返回里 `origin` / `destination` / `center` 的 `name` 用匹配到的地点名，有 `adname` 就加 `district`。
- `weather` 保持现有的地理编码路径。

测试（桩响应）：POI 与地理编码坐标不同时用 POI 的、且不调地理编码；门牌地址走地理编码；POI 为空退回地理编码；没给城市且同名跨城回 `ambiguous_place`；`weather` 不调 POI 搜索。

## 2. 公交线路方向（同文件 `_summarize_transit`）

高德线路名形如 `地铁2号线(蟠祥路·国家会计学院--浦东1号2号航站楼)`，即（起点--终点），模型把起点读成了方向。改成 `乘地铁2号线（开往浦东1号2号航站楼方向，虹桥火车站→陆家嘴，12站）`。名字不是这个格式的原样保留。

## 3. 链接放行按整条比较（`knowledge_tools._url_is_user_provided`）

`target` = 要读的链接去协议头、去末尾标点和 `/`、再做百分号解码。在同样解码过的用户原话里查找（不分大小写），两侧都满足才放行：

- 前面是：文本开头、`://`，或一个不属于 `[A-Za-z0-9._%@/\-]` 的字符。
- 后面紧跟的那串连续 ASCII 可见字符里只有标点和 `/`（现有的 `_URL_TRAILING_PUNCT`）。

测试（现有用例保留）：

| 用户原话里有 | 要读 | 结果 |
| --- | --- | --- |
| `看看 https://example.com/ ，这是什么` | `https://example.com/`、`https://example.com` | 放行 |
| `https://example.com/post.`（英文句号） | `https://example.com/post` | 放行 |
| `https://zh.wikipedia.org/wiki/上海` | 同一链接的百分号编码形式 | 放行 |
| `https://example.com/a` | `…/a?x=1`、`…/a/b` | 拒绝 |
| `https://evil-example.com`、`https://evil.com/r/example.com` | `https://example.com` | 拒绝 |

## 4. `rag` 短资料整篇返回（`knowledge_tools._build_context`）

文本命中（非图片说明）时按 `source_path` 读原文件（复用 `_data_file`）：整篇不超过 3000 字就返回整篇，同一文件的其他命中跳过；读不到或超长按现在的片段返回。测试：同一短文件命中 3 段 → 只出一条且含全文；长文件 → 仍是片段。

## 5. `rag` 出错文案

异常时返回 `Error: 知识库暂时读取失败（详情见服务端日志）。`，不把异常原文交给模型（实测回复里向用户讲了 manifest 路径异常）。

## 6. 画图（提交二）

1. `deploy/sandbox/requirements.txt`：`matplotlib==3.10.9` → `matplotlib==3.11.2`。架构师在本地验过：3.11.2 能认到 `.ttc` 里的全部字面，现有 `matplotlibrc` 不改就解析到 `Noto Sans CJK SC`（常规、粗体都是），现有字体自检通过，`seaborn==0.13.2` 画图无告警。3.10.9 下该名字查不到。
2. 字体自检加一条断言：`fm.get_font(fm.findfont("Noto Sans CJK SC", fallback_to_default=False)).family_name == "Noto Sans CJK SC"`（`fm` 即 `matplotlib.font_manager`）。
3. 默认镜像名升到 `gnk48-python-ds:v3`：改全仓库提到 `:v2` 为现行版本的地方（`app/config.py`、`.env.example`、两份 README、相关 smoke 测试），写上回退方法（`MODAL_IMAGE_NAME=gnk48-python-ds:v2`）。
4. `skills_member/matplotlib-chart/SKILL.md`“运行环境”一节加两句：`字体已配好，不要检查、安装或提取字体。`、`出图后最多读图复核一次，只改重叠、截断、缺字和数据错误，不做美化微调。`
5. 镜像由用户发布：`uv run python scripts/build_modal_image.py --name gnk48-python-ds:v3`（会产生少量费用）。你不要自己跑；在汇报里提醒用户先发布、验收全绿，再启动带新代码的机器人。

## 提交前与汇报

ruff、mypy、收集检查、全量测试。汇报：两个提交号、收集数、偏离之处。

## 合入后真机（用户做）

测试机网页端重跑下面几题（W03 先确认知识库数据在），把 `logs/` 发给架构师。

| 题 | 看什么 |
| --- | --- |
| W02 茶叶蛋 | 给出用量；≤3 / ≤2 |
| W03 知识库无记录 | ≤3 / ≤3 |
| W04 读网页 | ≤2 / 1，不走网络搜索 |
| W05 虹桥→外滩 | ≤3 / ≤2；下车站在浦西（如南京东路） |
| W06 外滩本帮菜 | 以浦西外滩为中心搜，距离合理 |
| W14 菜谱 + 路线 | 用量和路线都对，地铁方向写终点 |
| 随机画一张柱状图 | 中文正常；模型调用次数明显少于 24 |

次数指模型调用 / 工具调用。
