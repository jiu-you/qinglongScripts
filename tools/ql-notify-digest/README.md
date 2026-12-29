# 青龙 PushPlus 通知汇总

默认 `instant`，兼容原有单任务推送。启用 `digest` 后，以首个定时任务的**计划时间**（北京时间）为起点，在 `[起点, 起点 + N 小时)` 内按启用任务的 Cron 排程分组；等组内最后一个任务实际结束就发，不必等到窗口结束。没有通知的组不发送。手动运行仍然即时推送。

## 安装

需要有 `task_before.py` / `task_after.sh` 钩子和 `CronTriggers.system_dispatch_at` 的青龙版本、Python 3、Node.js、青龙内建的 `cron-parser` 和已配置的 PushPlus。将本目录放到容器可访问的位置，从容器内以青龙任务用户运行：

```sh
python3 /path/to/ql-notify-digest/install.py --config-dir /ql/data/config
```

安装会备份改动前的文件并保留已有钩子和配置，不修改任务排程，不需要重启。默认仍然即时发送。青龙保留 `QL_` 前缀，**不要在「环境变量」页面创建**这两个配置；请在「配置文件 → config.sh」中设置：

```sh
export QL_NOTIFY_MODE="digest"
export QL_NOTIFY_INTERVAL_HOURS="2"
```

`QL_NOTIFY_INTERVAL_HOURS` 支持 `1`–`24` 整数，不填或无效时使用 `2`。切回 `instant` 后新通知恢复直发，旧的待发批次不在即时模式下补发；建议在上一批发完后切换。窗口以创建时的排程为准，修改任务排程也建议避开正在汇总的窗口。

## 范围与恢复

- 钩子接入 Python `notify.send` / `__ql_notify__.send` 的常规两参数通知；显式自定义推送参数不拦截。直接请求推送接口的脚本、JS 通知或没有加载青龙 Python 前置钩子的隔离运行时，默认不拦截。自定义 Python 启动器可加载本工具后，改用 `checked_send(original_send, title, content)` 接入。
- 汇总使用当前配置的 PushPlus 渠道；不会把 PushPlus 凭据写入队列。发送失败会保留消息，并在后续定时任务退出时重试。强制中断未调用后置钩子的任务，后续会依据青龙终态回执补结算；未被调度的任务不视为完成。
- 状态数据库在 `config/ql-notify-digest/state/outbox.sqlite`。切回即时通知只需改 `config.sh`；如需卸载，先备份状态，再用安装备份恢复钩子。
- 本工具位于 `tools/`，青龙订阅应将 `tools` 加入黑名单，避免工具脚本被当成定时任务。

## 测试

在青龙容器中使用一个尚不存在的测试目录运行，测试使用假凭据和模拟发送端，不会发送真实通知：

```sh
PYTHONDONTWRITEBYTECODE=1 python3 /ql/data/config/ql-notify-digest/test_digest.py /ql/data/config/digest-test-run
```
