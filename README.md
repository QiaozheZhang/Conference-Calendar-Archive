# Conference Calendar Archive

将多个官方 iCalendar（`.ics`）订阅源聚合成一个永久订阅源，并保留所有曾经出现过的日历组件。

项目默认准备了 ICLR、ICML 和 NeurIPS 三个源槽位。通过 GitHub Actions 每四小时同步一次，再由 GitHub Pages 提供一个固定的 `conference-dates.ics` 地址。以后增加会议时只需要修改 `sources.json`，不需要修改聚合代码。

## 保留规则

- 官方源中的所有顶层日历组件都会保存，包括 `VEVENT`、`VTODO`、`VJOURNAL`、`VFREEBUSY`、`VTIMEZONE` 和未知组件；不会按“摘要、全文、通知”等类型过滤。
- 同一个源中，相同 `UID`（以及可选的 `RECURRENCE-ID`）视为同一事件。
- 官方更新同一事件时，发布日历显示最新版本；`data/archive.json` 同时保留全部历史版本。
- 事件从官方订阅源消失时，归档中不会删除它。
- 官方标记为 `STATUS:CANCELLED` 时原样保留取消状态。
- 不同订阅源之间不会擅自去重。发布时会生成稳定的全局 UID，避免两个来源使用相同 UID 时互相覆盖。
- 原始订阅 URL 不写入归档文件或公开日历。

## 文件结构

```text
calendar_archive/            聚合、解析和归档代码
data/archive.json            永久状态及事件版本历史
public/conference-dates.ics  提供给日历客户端的最终订阅文件
sources.json                 订阅源配置
tests/                       行为测试
.github/workflows/           定时同步与 GitHub Pages 发布
```

## 1. 获取三个官方订阅地址

分别在 ICLR、ICML、NeurIPS 官方 Dates 页面选择需要的日期类别，然后复制页面生成的 iCal Feed URL。若希望真正做到“官方源有什么就保留什么”，应勾选官网提供的全部日期类别，而不仅是 Paper Submissions。

这些 URL 可能包含账号令牌，不要提交到公开仓库。

## 2. 创建 GitHub 仓库

1. 新建一个 GitHub 仓库并上传本项目。
2. 打开 **Settings → Pages**。
3. 将 **Source** 设为 **GitHub Actions**。
4. 打开 **Settings → Secrets and variables → Actions**。
5. 新建 Repository secret：`CALENDAR_SOURCE_URLS`。

Secret 内容是一个 JSON 对象：

```json
{
  "iclr": "https://iclr.cc/你的实际订阅地址",
  "icml": "https://icml.cc/你的实际订阅地址",
  "neurips": "https://neurips.cc/你的实际订阅地址"
}
```

JSON 的键必须与 `sources.json` 中的 `id` 完全一致。

## 3. 首次运行

打开仓库的 **Actions → Sync conference calendar archive → Run workflow**。

工作流会依次：

1. 运行测试；
2. 获取所有启用的官方订阅源；
3. 合并并提交 `data/archive.json` 和 `public/conference-dates.ics`；
4. 发布 GitHub Pages。

发布后的订阅地址通常是：

```text
https://你的用户名.github.io/仓库名/conference-dates.ics
```
(此地址订阅通常失败，可采用raw文件进行订阅或者自定义域名即可)

在 Mac 日历中选择 **文件 → 新建日历订阅**，粘贴该地址，并将自动刷新设置为每小时。

## 新增会议订阅源

在 `sources.json` 的 `sources` 数组中增加一项：

```json
{
  "id": "aistats",
  "name": "AISTATS"
}
```

然后在 `CALENDAR_SOURCE_URLS` Secret 中增加对应 URL：

```json
{
  "iclr": "...",
  "icml": "...",
  "neurips": "...",
  "aistats": "https://example.org/aistats-private-feed.ics"
}
```

再次手动运行工作流，或者等待下一次定时同步即可。`id` 一旦投入使用，建议不要修改；它是事件永久身份的一部分。

### 使用公开 URL

如果订阅地址本身不含私人令牌，也可以直接写进 `sources.json`：

```json
{
  "id": "public-conference",
  "name": "Public Conference",
  "url": "https://example.org/conference-dates.ics"
}
```

也可以使用单独的环境变量：

```json
{
  "id": "another-conference",
  "name": "Another Conference",
  "url_env": "ANOTHER_CONFERENCE_ICS_URL"
}
```

本地运行时设置该环境变量即可；在 GitHub Actions 中，推荐统一使用 `CALENDAR_SOURCE_URLS`。

## 停用订阅源

将配置项设为：

```json
{
  "id": "old-source",
  "name": "Old Source",
  "enabled": false
}
```

停用只会停止后续抓取，已经归档的事件仍会保留并继续发布。

## 本地测试与同步

运行测试：

```bash
python -m unittest discover -s tests -v
```

本地同步：

```bash
export CALENDAR_SOURCE_URLS='{"iclr":"https://...","icml":"https://...","neurips":"https://..."}'
python -m calendar_archive.cli sync
```

代码只使用 Python 标准库，不需要安装第三方依赖。

## 故障处理

- 某个源暂时不可访问时，其他成功来源仍会合并，已有历史不会丢失；工作流最后会标记失败以便你收到通知。
- 请求支持 `ETag` 和 `Last-Modified`，未变化的官方源可以返回 `304 Not Modified`。
- 每个源默认最大允许 20 MiB，避免错误 URL 或异常响应占用过多资源。
- 工作流每四小时的第 17 分钟运行，避开 GitHub Actions 常见的整点高峰。
- 每月写入一次 `data/heartbeat.txt`，避免公开仓库长期没有会议变更时被判定为无活动。

## 隐私说明

最终 `conference-dates.ics` 是公开文件，里面会包含官方源提供的事件内容，但不会包含订阅源 URL。请不要把私人安排混入这些源，也不要把带令牌的源地址直接写进公开配置。
