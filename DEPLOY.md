# 部署指南

从零部署 [Red-DiscordBot](https://github.com/Cog-Creators/Red-DiscordBot)，并装上本仓库的 `rpsarena` 插件。照着做大约需要 20 分钟，不需要有运行机器人的经验。

本文依据 Red 官方文档和 Red 3.5.25 的源码写成。标明“官方命令”的内容照抄自 Red 官方文档，出处列在最后一节。标明“社区”的内容不是官方的，我们没有实测过。

下文用 `[p]` 表示命令前缀。前缀是你在首次启动时自己选的，比如选了 `!`，那么 `[p]load rpsarena` 就是在 Discord 里输入 `!load rpsarena`。写成 `/黑暗决斗`、`/桃桃币`、`/二桃杀三士 …` 或 `/猜拳天梯管理 …` 的命令是斜杠命令，在输入框里打 `/` 就能选到。已经装过旧版本的，看[更新指南](UPDATE.md)。

## 流程总览

1. 在 Discord 开发者后台创建机器人，拿到令牌，打开两个意向开关。
2. 安装 Red。需要 Python 3.8.1 到 3.11。
3. 创建实例并首次启动：输入令牌，选一个命令前缀。
4. 用控制台打印的邀请链接把机器人拉进服务器。
5. 安装 `rpsarena`，做首次设置，启用斜杠命令，发布面板。
6. 需要常驻运行的话，改成 systemd 服务。

建议先用一个专门的测试服务器和一个单独的机器人应用完整走一遍，再部署正式环境。插件里流转的是有实际价值的货币。

## 1. 创建 Discord 机器人

1. 打开 <https://discord.com/developers/applications>，点击 **New Application**。
2. 起个名字，勾选同意服务条款，点击 **Create**。
3. 取消勾选 **User Install**，把 **Install Link** 设成 **None**。确认 **Require OAuth2 Code Grant** 没有勾选。
4. 进入 **Bot** 页面，点击 **Reset Token**，再点击 **Copy**。这就是令牌，只显示这一次，先存到安全的地方。
5. 在同一页往下找到 **Privileged Gateway Intents**，打开 **Server Members Intent** 和 **Message Content Intent**，保存。

令牌等同于机器人的密码。不要发到群里，不要提交进代码仓库。泄露了就在同一页面重新 Reset Token。

两个意向开关缺一不可，少开任何一个 Red 都连不上 Discord。

## 2. 安装 Red

Red 3.5.25 是当前的最新稳定版，支持 Python 3.8.1 到 3.11。下面的命令都用 Python 3.11。本项目的插件用不到 Red 自带的音乐模块，安装时不需要额外的组件。

### Linux（Debian 12）

官方命令：

```
sudo apt update
sudo apt -y install python3 python3-dev python3-venv git openjdk-17-jre-headless build-essential nano

python3.11 -m venv ~/redenv
source ~/redenv/bin/activate

python -m pip install -U pip wheel
python -m pip install -U Red-DiscordBot
```

### Linux（Ubuntu 24.04）

Ubuntu 24.04 自带的 Python 是 3.12，Red 不支持，要先按[官方的 Ubuntu 指南](https://docs.discord.red/en/stable/install_guides/ubuntu-2404.html)装好 Python 3.11。之后的创建虚拟环境、安装、启动命令和 Debian 12 完全相同。

### Windows

先从 <https://www.python.org/downloads/> 安装 Python 3.11，安装时保持默认选项。

然后打开**命令提示符**：按 Win+R，输入 `cmd`，回车。下面的命令在 PowerShell 里不能用。

```
py -3.11 -m venv "%userprofile%\redenv"
"%userprofile%\redenv\Scripts\activate.bat"
python -m pip install -U pip wheel
python -m pip install -U Red-DiscordBot
```

Red 官方的 Windows 指南用 Chocolatey 安装全部前置软件。如果上面的安装过程报缺少编译工具，按[官方的 Windows 指南](https://docs.discord.red/en/stable/install_guides/windows.html)把前置软件装齐。

### macOS

先按[官方的 macOS 指南](https://docs.discord.red/en/stable/install_guides/mac.html)装好 Homebrew、Git 和 Python 3.11，并照着设置好 PATH。然后：

```
python3.11 -m venv ~/redenv
source ~/redenv/bin/activate
python -m pip install -U pip wheel
python -m pip install -U Red-DiscordBot
```

### Docker（社区）

Red 官方没有 Docker 镜像，也没有 Docker 指南。下面取自社区维护的镜像 [PhasecoreX/docker-red-discordbot](https://github.com/PhasecoreX/docker-red-discordbot)，我们没有实测过。

`docker-compose.yml`（该镜像给出的示例，改了两处：镜像标签加了 `:core`，这是不带 Java 的版本；`TZ` 换成了上海时区）：

```yaml
version: "3.2"
services:
  redbot:
    container_name: redbot
    image: phasecorex/red-discordbot:core
    restart: unless-stopped
    volumes:
      - ./redbot:/data
    environment:
      - TOKEN=your_bot_token_goes_here
      - PREFIX=.
      - TZ=Asia/Shanghai
      - PUID=1000
```

令牌通过 `TOKEN` 环境变量传入，首次启动时会写进 Red 的配置，之后可以把这个变量删掉。

## 3. 创建实例并首次启动

以后每次要用 `redbot` 命令，都先打开终端激活虚拟环境：Linux 和 macOS 执行 `source ~/redenv/bin/activate`，Windows 在命令提示符里执行 `"%userprofile%\redenv\Scripts\activate.bat"`。

1. 运行 `redbot-setup`，它会依次问三件事：
   - 实例名。下文以 `apercus` 为例。
   - 数据目录。直接回车，用默认位置。
   - 存储后端。直接回车，用默认的 JSON，不需要数据库。
2. 启动：`redbot apercus`。
3. 按提示粘贴令牌。如果看到 “That doesn't look like a valid token.”，说明令牌没复制完整。
4. 按提示选一个命令前缀，比如 `!`。前缀不能以 `/` 开头。
5. 连接成功后，控制台会打印一行 `Invite URL: ...`。

创建这个 Discord 应用的账号会自动成为机器人主人。只有负责托管机器人的人才应当是主人。极端情况下 Red 找不到主人会直接退出，并在控制台列出处理办法，照着做即可。

停止机器人：在 Discord 里由机器人主人执行 `[p]shutdown`。回到控制台按 Ctrl+C 也能停，但 Red 会提示不建议这样做。

## 4. 邀请机器人进服务器

1. 复制控制台里的 `Invite URL`，在浏览器打开。
2. 选择服务器，确认授权。

这个链接不带任何权限。授权页上的权限需要自己勾选，本项目至少要有下面三项，在放面板的频道里生效即可：

- **发送消息**（Send Messages）
- **嵌入链接**（Embed Links）
- **读取消息历史**（Read Message History）
- **管理消息**（Manage Messages）——比分卡被聊天顶走时，机器人要把旧卡删掉、把最新比分重发到频道底部

机器人还要能看到这个频道。新服务器的默认身份组一般已经允许，如果有人改过 `@everyone` 的权限，需要确认一下。

## 5. 安装 rpsarena 并首次设置

### 安装插件

在 Discord 里执行（需要机器人主人）：

```
[p]repo add rpsarena https://github.com/apercus-ai/rpsarena
[p]cog install rpsarena rpsarena
[p]load rpsarena
```

也可以手动安装：把本仓库的 `rpsarena` 文件夹复制到数据目录下的 `cogs` 目录里，必须直接放在 `cogs` 下，然后执行 `[p]load rpsarena`。Docker 方式下请用上面的 Downloader 命令。

### 首次设置

在 Discord 里执行（需要服务器所有者或管理员）：

```
[p]bankset creditsname 桃贝       货币名称
[p]bankset registeramount 1000    新账户的初始余额，只对之后新建的账户生效
[p]economyset paydaytime 9999d    把 Red 自带 payday 的间隔调到足够长
```

Red 自带的 `[p]payday` 默认每 5 分钟可领 120，会和插件的救济金叠加，所以要把间隔调长。不要用卸载 Economy 模块的方式关掉它：`[p]bank balance` 等命令也在这个模块里，卸载后这些命令就没了；玩家仍可用插件自带的 `/桃桃币` 查看自己的余额。

想让 Red 自带命令的提示显示中文，可以执行 `[p]set locale zh-CN`。Red 自带的中文翻译只覆盖一部分。

### 启用斜杠命令

插件的成员命令和管理员命令都以斜杠命令提供，包括 `/黑暗决斗`、`/桃桃币`、`/二桃杀三士` 和 `/猜拳天梯管理`。`/黑暗决斗`、`/桃桃币` 和二桃杀三士的子命令用前缀输入只会得到一句提示。需要机器人主人启用并同步一次：

```
[p]slash enablecog rpsarena
[p]slash sync
```

- `enablecog` 后面写的是模块名 `rpsarena`，区分大小写。启用的是整个插件，`/黑暗决斗`、`/桃桃币` 和 `/二桃杀三士` 会一起启用，不需要单独再执行一次。
- 同步成功后，告诉成员按 Ctrl+R 刷新 Discord，新命令才会出现。
- 不要用带服务器参数的写法，比如 `[p]slash sync 某个服务器`：它在这个版本里不会推送任何命令，还会清空那个服务器里已有的斜杠命令。
- 没有“管理服务器”权限的成员看不到、也用不了 `/猜拳天梯管理`。服务器管理员可以在 Discord 的服务器设置里打开“整合”（Integrations），调整每个命令谁能用。

如果 `[p]slash sync` 没有成功（Discord 里只提示 “Error in command 'slash sync'. Check your console or logs for details.”），说明机器人进这个服务器时没有带上斜杠命令的授权。补授权不需要把机器人踢出去：

```
[p]inviteset commandscope
[p]invite
```

第二条会私信给你一条新的邀请链接。由服务器所有者，或有“管理服务器”权限的人打开它，选择服务器，确认授权，然后重新执行 `[p]slash sync`。

不启用斜杠命令也能玩：成员用面板上的按钮，管理员用前缀命令，比如 `[p]猜拳天梯管理 开启`。

### 发布面板

在要放面板的频道执行 `/猜拳天梯管理 开启`。斜杠命令还没启用时，用 `[p]猜拳天梯管理 开启`。执行的人需要有“管理服务器”权限；服务器所有者、在 Red 里被设为管理员的人和机器人主人也可以。

面板的标题是“桃桃市 · 地下赌场”，上面有三个按钮：选择游戏、排行榜、每日领取。点“选择游戏”会弹出一条只有自己可见的菜单，列出猜拳挑战、猜拳应战、断桥开桌、断桥加入、断桥离桌、断桥开始、断桥取消、二桃设宴、二桃赴宴和二桃撤宴。

成员也可以输入 `/黑暗决斗` 打开只有自己可见的分页面板：首页的“个人”“排行榜”“游戏”三个按钮会原地切换页面，游戏页里再选猜拳、断桥或二桃，每页都有“返回”；二桃页还有“二桃榜”按钮。输入 `/桃桃币` 可以查看自己当前有多少桃桃币。完整规则见 [README](README.md)。

### 存邀请码

想给每天的第一名发邀请码，就往第一名的库存里存。每执行一次加一个，可以一次存好几天的量：

```
/猜拳天梯管理 兑换码 名次:1 兑换码:第一个码
/猜拳天梯管理 兑换码 名次:1 兑换码:第二个码
```

用斜杠命令输入，兑换码不会出现在频道里。给其他名次存，把名次换掉即可。详见[更新指南](UPDATE.md)里“邀请码可以多存”一节。

### 可选：让救济金只发给输光的人

救济金只在余额低于 5 时才能领，但成员可以先把余额转给别人、领完再转回来。要堵住这个口子，可以用 Red 自带的权限模块关掉成员之间的转账。先由机器人主人加载权限模块，再由服务器所有者或管理员设置规则：

```
[p]load permissions
[p]permissions setdefaultserverrule deny "bank transfer"
[p]permissions addserverrule allow "bank transfer" @管理员身份组
```

把第三条里的身份组换成你们管理员实际拥有的身份组。Discord 的“管理员”权限本身不会豁免这条规则，只有机器人主人不受限制。想连老虎机也关掉，再执行 `[p]permissions setdefaultserverrule deny slot`。想撤销对转账的限制，把第二条里的 `deny` 换成 `clear` 再执行一次。

## 6. 常驻运行（Linux，systemd）

先按第 3 节交互式启动过一次，让令牌和前缀保存下来。

1. 新建 `/etc/systemd/system/red@.service`，内容如下。这是 Red 官方给出的模板，把 `path` 换成虚拟环境里 Python 的完整路径，把两处 `username` 换成运行机器人的系统用户名。Python 的路径这样查：激活虚拟环境，执行 `/usr/bin/which python`。

   ```
   [Unit]
   Description=%I redbot
   After=multi-user.target
   After=network-online.target
   Wants=network-online.target

   [Service]
   ExecStart=path -O -m redbot %I --no-prompt
   User=username
   Group=username
   Type=idle
   Restart=on-abnormal
   RestartSec=15
   RestartForceExitStatus=1
   RestartForceExitStatus=26
   TimeoutStopSec=10

   [Install]
   WantedBy=multi-user.target
   ```

2. 加载并启动，开机自启：

   ```
   sudo systemctl daemon-reload
   sudo systemctl enable --now red@apercus
   ```

3. 看日志：`sudo journalctl -eu red@apercus -f`。停止：`sudo systemctl stop red@apercus`。

服务里的 `--no-prompt` 禁止控制台输入。令牌或前缀还没保存时，服务会直接退出，日志里是 “Token and prefix must be set in order to login.”。

Red 默认不监听任何端口，服务器不需要开放入站端口，能访问外网即可。

## 7. 验证清单

找一位同事，或者用小号，一起走一遍：

- [ ] 机器人在服务器里显示为在线，`[p]ping` 有回复。
- [ ] `[p]load rpsarena` 没有报错。
- [ ] `[p]slash enablecog rpsarena` 和 `[p]slash sync` 都成功。按 Ctrl+R 后输入 `/黑暗决斗`，能看到个人、排行榜、游戏三个按钮；点“游戏”能看到猜拳、断桥和二桃；输入 `/桃桃币`，能看到自己当前余额；输入 `/二桃杀三士`，能看到设宴、赴宴、撤宴三个子命令；没有“管理服务器”权限的账号看不到 `/猜拳天梯管理`。
- [ ] 有“管理服务器”权限的账号执行 `/猜拳天梯管理 开启`，频道里出现标题为“桃桃市 · 地下赌场”的面板，选择游戏、排行榜、每日领取三个按钮都在。
- [ ] 两个账号各执行一次 `[p]bank balance`，余额都是 1000，货币名是“桃贝”。
- [ ] 账号 A 点“选择游戏”，选“猜拳挑战”，押注填 `10`，等待时间填 `2`，提交成功。面板的“等待应战”里出现 A，写着“押注 10”和失效时间。
- [ ] 账号 B 点“选择游戏”，选“猜拳应战”，看到一条只有自己可见的列表，选中 A 的挑战，对局开始。面板上 A 的挑战消失。
- [ ] 频道里出现一条“对阵”消息。双方各收到一条只有自己可见的出拳消息，20 秒内点选。
- [ ] 发起挑战后，频道里出现“猜拳挑战”邀请卡片，第三人点“接受”也能开局；发起者点“取消”后卡片变灰。
- [ ] 连发几十条聊天消息把对阵卡顶走，下一局开始时频道底部出现新的比分卡，旧卡被删除（需要“管理消息”权限）。
- [ ] 对局结束后，“对阵”消息显示比分和结果，不显示双方出了什么拳。押 10 的一局结束后，赢家的余额从 1000 变成 1008，输家变成 990，另有 2 进了奖池。
- [ ] 账号 A 输入 `/黑暗决斗` 并点“个人”，显示刚才那局之后的积分和胜负。
- [ ] 账号 A 点“每日领取”被拒绝，提示救济金只在余额低于 5 时可领。A 用 `[p]bank transfer @账号B 1008` 这样的命令把余额全部转给 B，金额填 A 此刻的余额（赢家是 1008，输家是 990），然后再点“每日领取”，收到 200；当天再点一次被拒绝。
- [ ] 执行 `/猜拳天梯管理 兑换码 名次:1 兑换码:测试码`，回复“已加入第 1 名的兑换码，当前存有 1 个”。再执行 `/猜拳天梯管理 结算赛季`，排第一的人（至少打过一局才会上榜）收到机器人的私信，内容是“恭喜你成为今日黑暗决斗的王者！这是网关邀请码：测试码”和注册网址。
- [ ] 点“选择游戏”，选“断桥开桌”，创建成功；或输入 `/黑暗决斗`，依次点“游戏”“断桥”“开桌”并在弹窗里填等待 2 分钟。频道里出现标题为“断桥”的桌卡，显示房主、人数 1、门票 20 桃贝，桌卡上有“加入”“开始”“离桌”“取消”四个按钮。
- [ ] 第二、第三个账号用“选择游戏”里的“断桥加入”或点桌卡上的“加入”上桌，余额各减 20，桌卡人数更新为 3。房主点“开始”，对局开始，桌卡按钮消失，并显示 3 轮、4 座桥。
- [ ] 每轮每人收到一条只有自己可见的选桥消息，30 秒内选择。至少两人选同一座桥时，频道里新发的一条“断桥 · 第 N/M 轮”结果写明这座桥“同桥，全部坍塌”；只有一人选的桥写明得分；没选的人本轮 0 分。开局桌卡保持开局状态，揭晓前桌卡不显示任何人的选桥内容。
- [ ] 最终结算单独发一条“断桥 · 结算”面板，列出名次、奖金、手续费和余数。余额变化与结算面板一致：奖金是门票总额的 90%，10% 手续费和余数进入奖池；并列时合并对应名次的份额再平分。原桌玩家点“再来一局”，会按 20 桃贝开一桌新的断桥。
- [ ] 再开一桌，三人上桌后，第三人在等待阶段点“离桌”，余额退回 20，桌卡人数变回 2；房主点“取消”，剩下两人各退回 20。
- [ ] 开一桌等 1 分钟，只有两个人时到点自动取消，门票各退回 20；有三个人时到点自动开始。
- [ ] 对局进行中重启机器人，重启后桌卡显示“断桥因重启取消”，三人的 20 桃贝门票都退回。
- [ ] 点“选择游戏”，选“二桃设宴”，频道出现“二桃杀三士 · 毒桃宴”卡片，有“赴宴”“撤宴”两个按钮；设宴人余额减 50。点“撤宴”后 50 桃贝退回。再设宴，第二个账号点“赴宴”或执行 `/二桃杀三士 赴宴`，赴宴人余额也减 50，双方各收到一条只有自己可见的 1～9 号毒药消息。
- [ ] 两人在私密消息里各选一颗下毒（可以选同一号），公屏桌卡显示 9 颗编号桃子和押注信息并写明轮到谁；只有轮到的人点桌卡上的数字能吃桃，吃过的号变成 ❌。吃到毒桃时，桌卡揭晓两颗毒药的位置并写明胜者和中毒者，结果卡写明赢家获得 90、10 进入奖池和双方积分变化，有“再来一局”按钮。
- [ ] `/黑暗决斗` → 游戏 → 二桃页点“二桃榜”，能看到按胜场排的榜单；主面板和 `/黑暗决斗` 的排行榜页在天梯榜后也显示二桃榜。先连赢 3 局再输一局（终结连胜），或先连输 3 局再赢一局（连败翻身），结果卡显示彩头明细；个人页和天梯积分榜能看到二桃对局带来的积分、胜负和局数。
- [ ] 二桃杀三士进行中重启机器人，重启后旧桌卡显示“毒桃宴因重启取消”，按钮消失，双方押注退回；关闭天梯时进行中的毒桃宴也会取消并退回押注。
- [ ] 对局进行中重启机器人，重启后双方的押注被退回，“对阵”消息显示对局已取消。

最后几条会用到第 6 节的服务，或者在前台停止再启动。

## 8. 日常运维

更新 Red（3.5.25 及以上）：先停止机器人，激活虚拟环境，执行 `redbot-update`，再启动。

### 更新插件

当前版本包含猜拳天梯、断桥和二桃杀三士。已经部署过旧版本的，不用重新创建机器人或 Red 实例，更新插件后重载即可。

用 Downloader 安装的：

```
[p]cog update rpsarena
[p]reload rpsarena
[p]slash sync
```

如果之前没有启用过斜杠命令，先执行 `[p]slash enablecog rpsarena`，再执行 `[p]slash sync`。手动安装的，用新的 `rpsarena` 文件夹替换旧的，再执行 `[p]reload rpsarena`。

更新前确认没有对局正在进行。重载会取消等待中或进行中的断桥桌并退回门票；已经生成结算结果、只是奖金没发完的桌会继续发奖；进行中的毒桃宴也会取消，桌卡改成取消说明。详细升级说明见[更新指南](UPDATE.md)。

本次更新为成员记录新增 `stat_day`、为服务器记录新增 `season_final`，首次加载自动补齐默认值，无需迁移数据。注意两点：升级当天所有玩家的当日局数、胜、负会显示为 0（积分与奖池结算不受影响），各自完成当天第一局后恢复正常；跨零点才出结果的对局和断桥桌算新赛季的成绩（积分从 0 分起算，之后的对局在它的基础上继续），不参与上一赛季的结算排名（结算按零点前的快照发奖）；断桥桌以出结果的那一刻为准，奖金补发不改变归属，升级前已出结果但还没写完记录的桌仍按写记录时的时钟算。

备份：建议先停止机器人，激活虚拟环境，执行 `redbot-setup backup apercus`。备份包含 Red 和各插件保存在数据目录里的全部数据，不包含通过 Downloader 安装的插件，也不包含手动放进 `cogs` 目录的插件。

数据目录的默认位置：

| 系统 | 位置 |
|---|---|
| Linux | `~/.local/share/Red-DiscordBot/data/<实例名>` |
| macOS | `~/Library/Application Support/Red-DiscordBot/data/<实例名>` |
| Windows | `%LOCALAPPDATA%\Red-DiscordBot\Red-DiscordBot\data\<实例名>` |

令牌以明文保存在数据目录的 `core/settings.json` 里。备份数据目录时注意不要把它传到不安全的地方。

## 9. 常见问题

| 现象 | 原因 | 处理 |
|---|---|---|
| 启动时提示 “Red requires all Privileged Intents to be enabled.” | 开发者后台的两个意向开关没打开 | 回到第 1 节第 5 步，打开后保存，再重启机器人 |
| 启动时提示 “This token doesn't seem to be valid.” | 令牌错误或已被重置 | 按提示重置令牌，粘贴新的 |
| 启动时提示 “That doesn't look like a valid token.” | 令牌没复制完整 | 重新复制，完整粘贴 |
| 输入 `[p]...` 命令没有反应 | 前缀不对，或者 Red 自己的设置里关掉了 Message Content Intent | 用首次启动时选的前缀；运行 `redbot --edit apercus` 检查意向设置 |
| 安装 Red 时提示 Python 版本不支持 | 用了 Python 3.12 或更高版本 | 改用 Python 3.11 |
| Windows 下 `"%userprofile%\redenv\Scripts\activate.bat"` 没反应 | 在 PowerShell 里执行了 | 换成命令提示符 |
| 命令提示没有权限 | Red 自带命令多数只允许机器人主人使用 | 确认当前账号是不是创建 Discord 应用的账号。机器人主人可以用 `[p]diagnoseissues` 查原因 |
| `[p]bank balance` 提示找不到命令 | Economy 模块被卸载了 | `[p]load economy`，改用调长 payday 间隔的方式 |
| 输入 `/黑暗决斗` 或 `/二桃杀三士` 找不到命令 | 斜杠命令还没启用或同步，或者 Discord 客户端没刷新 | 按第 5 节“启用斜杠命令”操作，然后按 Ctrl+R |
| `[p]slash sync` 提示 “Error in command 'slash sync'...” | 机器人缺少斜杠命令的授权 | 按第 5 节“启用斜杠命令”补授权，再重新同步 |
| 普通成员看不到 `/猜拳天梯管理` | 正常，这一组只对有“管理服务器”权限的人可见 | 不用处理 |
| 用前缀输入 `黑暗决斗` 或 `/二桃杀三士` 的子命令只得到一句提示 | 这些操作要弹出私密面板、私密消息或面板菜单，只有斜杠命令和面板按钮能做 | 改用 `/黑暗决斗`、`/二桃杀三士`，或点公共面板上的按钮 |
| 点“每日领取”被拒绝 | 余额不低于 5，救济金只发给余额低于 5 的人 | 输光以后再领 |
| 面板还是旧样式 | 重载后插件会自动刷新面板；仍是旧样式，多半是面板消息被删或机器人缺少权限 | 确认面板还在、机器人有“发送消息”“嵌入链接”“读取消息历史”权限；仍不行就执行一次 `/猜拳天梯管理 关闭`，再执行 `/猜拳天梯管理 开启` |
| 面板发不出来，或者面板不刷新 | 机器人在该频道缺少“发送消息”“嵌入链接”或“读取消息历史”权限 | 到服务器设置里给机器人的身份组加上 |
| 收不到邀请码私信 | 多半是该账号关闭了“允许服务器成员的私信” | 这个码已经作废并记在机器人日志里，由管理员对照日志手动补发。想以后能收到，在该服务器的隐私设置里打开 |

## 10. 参考来源

- [Red 官方文档首页](https://docs.discord.red/en/stable/)
- [创建 Discord 机器人应用](https://docs.discord.red/en/stable/bot_application_guide.html)
- [意向开关说明](https://docs.discord.red/en/stable/intents.html)
- [斜杠命令指南](https://docs.discord.red/en/stable/guide_slash_and_interactions.html)
- [Debian 12 安装指南](https://docs.discord.red/en/stable/install_guides/debian-12.html)、[Ubuntu 24.04 安装指南](https://docs.discord.red/en/stable/install_guides/ubuntu-2404.html)、[Windows 安装指南](https://docs.discord.red/en/stable/install_guides/windows.html)、[macOS 安装指南](https://docs.discord.red/en/stable/install_guides/mac.html)
- [用 systemd 开机自启](https://docs.discord.red/en/stable/autostart_systemd.html)
- [更新 Red](https://docs.discord.red/en/stable/update_red.html)、[备份 Red](https://docs.discord.red/en/stable/backup_red.html)
- [PyPI 上的 Red-DiscordBot](https://pypi.org/project/Red-DiscordBot/)
- Docker 镜像（社区）：[PhasecoreX/docker-red-discordbot](https://github.com/PhasecoreX/docker-red-discordbot)
