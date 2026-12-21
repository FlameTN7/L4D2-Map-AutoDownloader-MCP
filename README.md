# AstrBot L4D2 群服地图下载插件 (`astrbot_plugin_l4d2_map`)

面向**同机部署（AstrBot + L4D2 服务端在同一台机器）**的一站式求生之路2创意工坊地图管理插件，支持 **`/map` 确定性指令** 与 **4 个精简 LLM Tool** 双模式运行，并针对**低上行带宽机器**优化。

> 同时保留 `server.py` 作为可选 MCP 兼容入口，与 AstrBot 插件共用同一套 `core/map_service.py`。

## MCP 模式的后台下载与自动报告

`server.py` 里的 `install_campaign` 默认 `async_mode=true`：提交下载后立即返回 `job_id`，不阻塞调用方。任务完成后自动把本次下载的 `.vpk`（含依赖）复制到上传目录，通过 OneBot v11 HTTP API 上传到群并发送完成报告。

需要的环境变量：

- `L4D2_ONEBOT_API`：OneBot HTTP API 地址，如 `http://172.19.0.2:3000`
- `L4D2_ONEBOT_TOKEN`：OneBot access token（可选）
- `L4D2_REPORT_GROUP`：报告发送的群号
- `L4D2_ONEBOT_UPLOAD_DIR`：宿主机上的上传暂存目录（需挂载进 OneBot 容器）
- `L4D2_ONEBOT_UPLOAD_PATH`：上述目录在 OneBot 容器里的路径

没配 OneBot 时后台任务照常跑，只是不自动上传/报告；仍可用 `get_download_job` 或 `stage_for_upload` 手动处理。

## 核心亮点

- **真异步下载 + 群聊主动推送**：预检通过后秒回“开始下载”，后台线程落盘完成后主动推送群聊通知（附带 **echocn 章节名** 方便直接换图，以及 **Steam 工坊订阅链接**），彻底告别 LLM 轮询与超时。
- **小上行带宽友好**：默认关闭自动传群文件（`upload_to_chat: false`），下完只发工坊链接避免打满上行卡死游戏服；如开启也受 `upload_max_mb` 上限保护。
- **双模式交互**：
  - `/map` 指令组：0 Token、秒响应，支持多候选 `/map pick 序号` 快捷选择与管理员专属运维命令。
  - 4 个精简 LLM Tool：自然语言说“帮我下死亡小镇”“最近有什么高难度新图”“服里有死亡中心吗”即可自动调用。
- **安全与权限防线**：
  - 黑名单**最高优先级**（永远高于 75 天去重名单，任何参数都不可绕过），支持 `filter.json` 热重载。
  - 普通群友受单图体积上限（默认 1500MB）、严格战役校验（拦截 Mod 与 `score <= 0` 物品）及去重限制保护；仅管理员可强下、删图、移入闲置目录、拉黑。
  - 依赖解析仅追踪结构化 `required_items` / `children`（含 Collection 合集展开），不再把作者简介里的无关 Mod 链接灌进服务器。
  - 下载器显式绕过 `HTTP_PROXY` 环境变量直连加速线路，先校验 `.tmp`（VPK 魔数 + header）再原子落盘；落盘和上传文件名都用工坊标题（不带数字 ID 前缀），旧版 `{workshop_id}_{title}.vpk` 仍可识别。

## 安装到 AstrBot（3 步）

1. 将整个项目目录放到 AstrBot 插件目录（例如 `AstrBot/data/plugins/astrbot_plugin_l4d2_map/`）：
   ```bash
   cp -r . /path/to/AstrBot/data/plugins/astrbot_plugin_l4d2_map
   ```
2. 重启 AstrBot（会自动根据 `requirements.txt` 安装依赖，也可手动 `pip install -r requirements.txt`）。
3. 在 AstrBot WebUI → 插件管理 → `astrbot_plugin_l4d2_map` 配置项中填写：
   - **必填**：`workshop_dir`（游戏服 `left4dead2/addons/workshop` 绝对路径）
   - **可选**：`idle_dir`、`filter_json_path`（指向已有 `l4d2_map_filter.json` 即可无缝沿用）、`http_proxy`（国内环境用于元数据查询，VPK 下载不走此代理）

## `/map` 指令一览

| 指令 | 权限 | 用途 |
|---|---|---|
| `/map help` | 所有人 | 查看帮助 |
| `/map get <图名\|ID\|链接>` | 所有人 | 下载地图（多候选自动暂存 3 分钟） |
| `/map pick <序号>` | 所有人 | 选择上次搜索/候选中的第 N 个下载 |
| `/map search <关键词>` | 所有人 | 融合搜索工坊 + 策展名单 |
| `/map new [天数]` | 所有人 | 最近 N 天新战役（默认 7 天） |
| `/map curated [关键词或标签]` | 所有人 | 查 echocn 人工策展名单（如 `高难度`） |
| `/map detail <ID\|链接>` | 所有人 | 查详情、评分、可信度、章节与系列 |
| `/map list [关键词]` | 所有人 | 查服务器已装地图与磁盘剩余空间 |
| `/map status` | 所有人 | 查后台下载队列进度 |
| `/map force <ID\|链接>` | 管理员 | 强下（绕过去重/Mod 拦截，黑名单不可绕过） |
| `/map idle [文件名]` | 管理员 | 无参同步闲置目录；带参把已装图移入闲置目录并去重 |
| `/map del <文件名或关键词>` | 管理员 | 删除服务器已装地图 |
| `/map ban <标题\|ID>` / `unban` / `banlist` | 管理员 | 黑名单管理（热生效） |
| `/map refresh` | 管理员 | 手动刷新 echocn 策展名单缓存 |

## 注册给 LLM 的 4 个工具

| 工具名 | 职责 |
|---|---|
| `l4d2_install_map` | 一站式预检并提交后台异步下载（下完主动推群，无需轮询） |
| `l4d2_search_maps` | 统一找图入口（融合 `auto` / `curated` / `new` / `mirror`） |
| `l4d2_get_map_detail` | 单图详情、战役评分、可信度与章节 |
| `l4d2_server_maps` | 只读查询服务器已装地图、磁盘剩余空间与下载队列 |

## 运行测试

```bash
python3 -m unittest discover -s tests -p "test_v4_*.py" -v
# 安装 pytest 后也可运行全量测试：
pytest -q
```
