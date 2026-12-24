# C老师｜新媒体内容生产与运营管理系统

面向 2–5 人新媒体小团队的内容生产与运营管理系统：选题库 → 选题会 → 加工中心 → 成片验收 → 四平台发布与数据 → 已发布数据视图。

四平台模型：抖音是主视频，微信视频号、小红书同步发同一视频，微信公众号按当天视频写文章。平台编号与选题编号对应，如 `L-038` → `DY-038 / SPH-038 / XHS-038 / WX-038`。

> 本包为 2026-12-24 线上版本脱敏快照：不含真实数据、账号、服务器地址、企业微信 CorpID/AgentID/Secret 与备案号。相关配置全部走环境变量 / 服务器本地凭据文件，见下文。

## 功能

- **选题库**：手机快速加选题（粘贴抖音分享口令自动提取链接、抓对标数据）、手动新增、活动记录；对标视频全站本页弹窗播放（每次点击现解析，不缓存视频），新页面打开为兜底（看评论）
- **选题会**：开会当天生成，逐条敲定/下周再议/暂缓/淘汰（点按钮即生效），一键下周再议，结束生成纪要，历史会议折叠与回收站；参会人账号多选
- **加工中心**：按选题会周分组（默认本周，可切全部），9 步流程：①原文案 ②深度拆解 ③C老师观点与语料 ④仿写脚本 ⑤是否已拍摄（实际拍摄日期）⑥标题封面简介 ⑦备注 ⑧选题验收 ⑨发布与数据；浅橙色 9 段进度条；长文折叠展开；**填写后自动保存**（关页面不丢，冲突只提醒不拦截）；每步可 `@` 账号（站内 + 企业微信通知，点击直达该步，无权限提醒双方）
- **审核中心**：仅管理员/验收角色可进；《成片验收表 V1.0》15 项逐项评，退回/重新提交、撤销验收；已验收按周折叠
- **发布与数据**：按周折叠，一键确认四平台已发布、撤销发布；实际发布时间自动记录，日历优先显示实际时间；24 小时/7 天/30 天数据任务，逾期提醒与已读同步；抖音自动抓数据、公众号官方接口同步、视频号/小红书手动录入
- **已发布数据视图**：统计周周三至下周二；本周总播放/阅读、总点赞、本周最佳播放编号、24h 最佳播放编号；负责人工作量（制作积压/待验收/补充/拆解仿写/验收/拍摄成片，导入批次不算手动补充）
- **负责人与通知**：选题人/制作/审核/数据录入负责人绑定账号，管理员可配置默认负责人与通知路由；通知中心只看自己的，可看已读状态；企业微信扫码登录 + 通知同步推送（可选）
- **账号权限**：管理员/编辑/验收/只读，账号软删除与恢复记录、最近登录时间，30 天记住登录
- **数据安全**：管理员一键备份/恢复（自动每日备份）、JSON 导出、CSV 数据导出
- **常用工具、提示词库**：团队共用链接与拆解/仿写提示词

## 技术

零依赖：Python 3.10+ 标准库 `http.server` + SQLite，前端内嵌在 `app.py`。企业微信隔离进程为 `wecom_identity.py`（可选，不配置则只有账号密码登录、站内通知）。

## 部署（Ubuntu + Nginx 反代，推荐）

```bash
# 1. 拉代码
sudo git clone <你的仓库地址> /opt/teacher-c-media-center
cd /opt/teacher-c-media-center

# 2. 本地环境文件（不要提交到 git）
sudo mkdir -p /etc/teacher-c-media-center
sudo cp .env.example /etc/teacher-c-media-center/media-center.env
sudoedit /etc/teacher-c-media-center/media-center.env   # 改 ADMIN_PASSWORD、SITE_ORIGIN、ICP_FILING
sudo chmod 600 /etc/teacher-c-media-center/media-center.env

# 3. 企业微信管理员映射（不用企微可写 {}，但文件需存在）
echo '{}' | sudo tee /etc/teacher-c-media-center/media_roles.json >/dev/null
sudo chmod 600 /etc/teacher-c-media-center/media_roles.json

# 4. 装 systemd 服务
sudo cp teacher-c-media-center.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now teacher-c-media-center
curl http://127.0.0.1:18743/health        # 应返回 {"ok": true}
```

Nginx 反代到 `127.0.0.1:18743` 并配 HTTPS 证书；本页播放对标视频需要 CSP 放行抖音播放器，例如：

```nginx
add_header Content-Security-Policy "default-src 'self'; frame-src https://open.douyin.com; frame-ancestors 'none'" always;
```

（其余 CSP 指令按你现网策略合并，不要直接覆盖掉已有的 script/style/img 等放行。）

浏览器打开你的域名，用用户名 `admin` + `ADMIN_PASSWORD` 登录，进「设置与备份」建团队账号、改默认负责人与通知路由。`ADMIN_PASSWORD` 只在首次初始化时用，之后在网页里改密码，并可从 env 文件里删掉这一行。

不用 systemd 也可以直接跑（本地试用）：

```bash
ADMIN_PASSWORD=改成强密码 SITE_ORIGIN=http://127.0.0.1:18743 python3 app.py
```

程序只监听本机高端口（`HOST` 必须为 `127.0.0.1`、`PORT>=1024`），对外靠 Nginx 反代。

### 环境变量

| 变量 | 说明 | 默认 |
|---|---|---|
| `ADMIN_PASSWORD` | 首次初始化管理员密码（仅首次） | 无，未设置且未初始化时登录返回 503 |
| `SITE_ORIGIN` | 对外访问地址（企微回调/通知链接/请求来源校验） | `https://example.com` |
| `ICP_FILING` | 登录页备案号（留空不显示） | 空 |
| `PORT` / `HOST` | 监听端口/地址 | `18743` / `127.0.0.1` |
| `DATA_DIR` | 数据目录（SQLite + 备份） | 程序目录下 `data/` |
| `WECOM_SOCKET` | 企业微信隔离进程 Unix socket | `/run/tc-media-wecom/id.sock` |
| `MEDIA_SAMPLE_DATA` | 设为 `yes` 时首次生成标明「测试」的示例数据 | 不生成 |

## 企业微信（可选）

扫码登录 + 通知推送需要一个企业微信自建应用，凭据只放在服务器本地，不进 git：

1. 企业微信管理后台建自建应用，可见范围包含团队成员；企业可信 IP 填服务器出口 IP；授权回调域名填你的域名。
2. 把 `wecom.example.json` 复制为 `/etc/teacher-c-media-center/wecom.json`，填入 CorpID、AgentID、Secret，`chmod 600`。
3. 装隔离进程服务：`sudo cp tc-media-wecom.service /etc/systemd/system/ && sudo systemctl daemon-reload && sudo systemctl enable --now tc-media-wecom`
4. 成员首次扫码会建只读账号；在「设置与备份」账号管理里把企微身份绑定到已有账号后，扫码即登录该账号，通知也会推到其企业微信。
5. 如需指定企微管理员，把 `media_roles.json` 写成 `{"<subject哈希>":"显示名"}`（哈希由隔离进程按 CorpID+UserID 生成，不要把原始 UserID 写进仓库）。

## 数据与迁移

- 真实数据不进 git：`.gitignore` 已排除 `data/`、`*.db`、`.env*`（示例除外）、备份与企微凭据。数据库里有密码哈希和公众号密钥，绝不能提交。
- 迁移服务器：旧站「设置与备份」下载备份 zip → 新站部署空站 → 恢复备份 → 团队切换。恢复会覆盖新站数据，不要在新站先录数据。
- 系统自动每日备份到 `DATA_DIR/backups/`；重要节点手动备份并下载到本地。

## License

见 [LICENSE](LICENSE)（仓库维护者选定后生效；未选定前默认保留全部权利）。
