# TMDB Host更新插件（V3）

定时从CheckTMDB项目获取最新的TMDB hosts列表，自动更新系统hosts文件，解决TMDB域名DNS污染导致无法访问的问题。本目录为 MoviePilot V3 适配版本。

## 功能特性

- 🔄 定时自动更新TMDB hosts
- 🌐 支持IPv4和IPv6双栈
- 🚀 支持GitHub镜像加速，镜像失败可自动切换
- ⚙️ 可配置更新间隔
- 👁️ 可视化查看当前生效hosts，支持手动编辑保存
- 🔌 一键手动更新
- 🧹 可选停用自动清理
- 🩺 Ping健康检查：可配置检查间隔、重试次数与重试间隔，域名不通自动拉取对比更新
- 🔔 异常通知开关（同标题通知去重，避免重复推送）
- ☁️ CloudFront IP 模式：Fastly CDN 段被墙时，解析 api.tmdb.org 的 CloudFront IP 替换写入 hosts
- 🛡️ Hosts 段隔离（`# TmdbHostUpdaterPlugin` 标记），不与其他修改 hosts 的插件冲突

## 数据来源

数据来自 [CheckTMDB](https://github.com/cnwikee/CheckTMDB) 项目，每日自动更新TMDB可用IP地址。

## 配置说明

### 基础配置

- **启用插件**：开启或关闭插件功能
- **启用IPv6**：是否同时获取和更新IPv6地址
- **更新间隔（小时）**：自动更新的时间间隔，默认6小时
- **停用清理Hosts**：停用插件时是否自动清除已写入的hosts
- **异常通知**：更新/健康检查异常时是否发送通知
- **自动切换镜像**：当前GitHub镜像不可用时自动切换备用镜像

### 健康检查

- **Ping健康检查**：是否启用持续连通性检查；关闭后仅每5分钟检查一次，TMDB域名全不通才触发拉取对比
- **健康检查间隔（分钟）**：持续检查的频率
- **重试间隔（分钟）** / **Ping重试次数**：不通时的重试策略
- **CloudFront IP**：开启后解析 api.tmdb.org 的 CloudFront IP 替换被墙的 Fastly IP（`use_cloudfront`）

连通性检测优先走 MoviePilot `/api/v1/system/nettest`（容器内应用层检测，比 ping 更准确），ping / TCP 探测作为兜底。

### 地址配置

- **IPv4 Hosts地址**：IPv4 hosts文件的URL，默认为CheckTMDB项目的IPv4地址
- **IPv6 Hosts地址**：IPv6 hosts文件的URL，默认为CheckTMDB项目的IPv6地址
- **GitHub加速镜像地址**：GitHub加速镜像地址，如 `https://gh-proxy.com/`，国内访问GitHub困难时配置
- **手动编辑Hosts**：完整 `/etc/hosts` 内容编辑框，每行一条 `IP 域名`，`#` 开头为注释，保存时校验格式

## 使用说明

1. 安装插件后，进入插件配置页面
2. 开启"启用插件"开关
3. 根据需要配置更新间隔、健康检查和其他选项
4. 如果GitHub访问缓慢，可配置GitHub加速镜像地址
5. 保存配置后，插件会在1分钟内执行首次更新
6. 在详情页可以查看当前生效的hosts、域名连通性（红绿灯+延迟）和最后更新状态
7. 点击"立即更新"按钮可以手动触发更新

## 注意事项

- 容器运行时更新的是容器内的hosts文件，而非宿主机
- 插件仅管理由它添加的hosts条目（带段标记），不会修改系统原有配置
- 如遇更新失败，请检查网络连接或配置GitHub镜像
- hosts数据来源于第三方项目，请自行验证可用性

## 版本

当前版本 v2.0.0（`system_version >= 3.0.0`）：

- 导入路径迁移至 `app.sdk.*`（events/logging/network/utilities）
- API 响应统一为 V3 标准 envelope（success/message/data）
- 6 个端点全部显式声明 response_model（Pydantic BaseModel）
