<!-- LANGUAGE-SWITCHER:START -->
**简体中文** | [English](./README.en.md)
<!-- LANGUAGE-SWITCHER:END -->

# ACE COMBAT 8 自动解锁 ACE 难度脚本

一个面向 Windows 的本地存档自动化工具，用于定位、校验、备份并解锁 ACE COMBAT 8 的 ACE 难度，然后重新计算游戏要求的 CRC-32。该工具验证的游戏版本为Ver.1.02.000。

> 非官方粉丝工具。请先阅读下方的“联网与风险”和“免责声明”。

## 功能概览

- 自动定位 `Campaign.sav`，支持默认路径、Steam 库路径和有限范围的回退搜索
- 校验 `GVAS`、`LiveCampaignSaveGame`、`SavedVersion = 38`、内部属性块和 CRC-32
- 已解锁的存档只读检查，不重复写入，也不重复添加已被游戏消耗的通知标记
- 未解锁时自动备份、修改、重算长度与校验，再重新解析验证
- 支持部分解锁状态修复、`--dry-run` 预览和显式指定存档路径
- 单文件 Python 脚本，无第三方依赖

## 一句话用法

先在 Steam 中完全退出游戏和 Steam、临时关闭 ACE COMBAT 8 的 Steam 云，然后运行：

```powershell
python Unlock-Ace.py --confirm-cloud-disabled
```

脚本会自动完成：定位存档 → 校验 GVAS 格式与 CRC → 判断是否已解锁 → 备份 → 写入 ACE 解锁状态 → 重算长度和 CRC → 重新解析验证。

只预览、不写文件：

```powershell
python Unlock-Ace.py --dry-run
```

也可以双击 `Run-Unlock-Ace.cmd` 运行，窗口会在结束后暂停以便查看输出。

## 环境要求

- Windows
- Python 3.10 或更新版本（测试环境为 Python 3.15）
- 不需要安装任何第三方 Python 包
- 支持当前游戏版本的 `SaveGames` 格式：`SavedVersion = 38`、`LiveCampaignSaveGame`、两个 `PackedData` 属性块
- 未来游戏更新若改变存档版本或结构，脚本会拒绝修改，不会猜测写入

## 脚本实际做了什么

锁定的存档会被写入三处状态：

1. `FeatureFlagMask` 的 bit 1（`AceDifficulty`）设为开。
2. `UnlockData` 中规则 `1800001` 的 `bIsActivated` 设为真。
3. 在 `MenuMiscFlags` 中追加 `ELiveMenuMiscFlagID::NewAceDifficulty` 通知标记（如果尚未存在）。

然后更新：

- `MenuMiscFlags` 的条目数和属性大小（仅当追加了标记）
- `PackedData` 数组长度和属性大小（仅当追加了标记）
- `Checksum`：按游戏算法 `zlib.crc32(PackedDataBytes, 0x41916EBD)` 重算

脚本不会修改 `SavedDifficulty`、任务完成记录、资金、飞机、武器、部件、涂装、勋章、音乐等数据，也不会改动 `OnlineAccount.sav`、在线缓存或回放文件。

如果存档已经解锁（`FeatureFlagMask` bit 1 已开且规则 `1800001` 已激活），脚本会直接报告“已解锁”，**不会做任何写入，也不会重新添加已被游戏消耗的通知标记**，因此可以反复运行。

如果只有部分解锁状态（例如功能位已开但规则未激活），脚本只修复缺失的部分，并保留其余状态。

## 自动检索位置

脚本按以下顺序寻找 `Campaign.sav`：

1. `%LOCALAPPDATA%\BANDAI NAMCO Entertainment\ACE COMBAT 8\Saved\SaveGames\Campaign.sav`
2. Steam 用户目录/兼容层目录和 Steam 库中的常见候选路径
3. 用户提供的 `--search-root`
4. 默认位置不存在时，在 LocalAppData、Roaming AppData、Saved Games、Documents 等根目录下查找名为 `ACE COMBAT 8` 的游戏目录

只有能通过以下检查的文件才会被采用：

- 文件头 `GVAS`
- 类名 `/Script/Live.LiveCampaignSaveGame`
- `SavedVersion = 38`
- 完整解析 `PackedData` 中的两个属性块
- `Checksum` 与实际 CRC 一致
- 存在 `FeatureFlagMask`、`UnlockData`、`MenuMiscFlags`、`SavedDifficulty`

多个有效候选但不是默认位置时，优先选择最近修改的文件；也可用 `--save` 显式指定。

## 参数

| 参数 | 用途 |
|---|---|
| `--dry-run` | 只检查并显示将要修改的内容，不备份也不写入 |
| `--confirm-cloud-disabled` | 确认已退出 Steam/游戏并临时关闭该游戏的 Steam 云；没有它时，锁定存档只报告计划，不写入 |
| `--save FILE` | 显式指定 `Campaign.sav`，不进行自动搜索 |
| `--search-root DIR` | 额外搜索根目录，可重复使用 |
| `--list` | 只列出脚本找到的候选存档和状态 |
| `--allow-running` | 不推荐。跳过 `steam.exe`、`AceCombat8.exe`、`start_protected_game.exe`、EasyAntiCheat 进程检查；仍不能消除云同步覆盖风险 |

示例：

```powershell
# 只检查
python Unlock-Ace.py --dry-run

# 指定另一份备份存档做预览
python Unlock-Ace.py --save "D:\Backup\Campaign.sav" --dry-run

# 额外搜索目录
python Unlock-Ace.py --search-root "D:\GameSaves" --dry-run

# 列出候选
python Unlock-Ace.py --list
```

## 备份与回退

真正写入前，脚本会在目标 `SaveGames` 目录下创建：

```text
backup_ace_auto\Campaign_YYYYMMDD_HHMMSS_pre-ace.sav
backup_ace_auto\Campaign_YYYYMMDD_HHMMSS_pre-ace.sav.sha256.txt
```

同时保留游戏自己的 `Campaign.sav.bak` 不变。

如果安装后想回退：

1. 完全退出游戏和 Steam，并再次临时关闭该游戏的 Steam 云。
2. 将 `backup_ace_auto` 中对应时间的 `*_pre-ace.sav` 复制回 `SaveGames\Campaign.sav`。
3. 启动游戏前确认文件大小和 SHA-256 与 `.sha256.txt` 一致。

## 安装后的 Steam 云同步步骤

游戏的 CRC 和存档结构正确，不等于 Steam 云不会用旧档覆盖它。推荐顺序：

1. Steam 库 → 右键 ACE COMBAT 8 → 属性 → 通用 → 临时关闭该游戏的 Steam 云。
2. 完全退出游戏和 Steam 。
3. 运行 `python Unlock-Ace.py --confirm-cloud-disabled`。
4. 保持云关闭，正常通过 Steam 启动游戏，进入战役或 Free Mission 的难度选择确认 ACE 可选。
5. 正常退出游戏，让游戏写回新的 `Campaign.sav`。游戏可能会消耗 `NewAceDifficulty` 通知标记、把 `SavedDifficulty` 设为 `Ace`，这是正常的；ACE 功能位和规则仍会保留。
6. 确认后重新开启该游戏的 Steam 云。若提示云冲突，选择上传/保留本地的新存档，不要选择远端旧档。

## 验证情况

- 未解锁的 SaveGame 38 存档：脚本输出与另一份已进入游戏确认过的解锁版逐字节一致。
- 游戏重新写回后的已解锁存档：识别为已解锁并保持只读，不重新添加已被游戏消耗的菜单标记。
- 重复运行：第二次运行不写入。
- 部分解锁状态：只开启功能位、只激活规则、或两者缺失但菜单标记存在时，均能修复到同一正确结果。
- 被破坏的 `PackedData` 和错误 CRC：拒绝修改。
- 未提供 `--confirm-cloud-disabled`：拒绝写入。
- 检测到 Steam/游戏/反作弊进程时：在创建备份前停止。
- `--allow-running`、`--save`、`--search-root`、默认位置和备用搜索位置：均通过。
- 写入后验证、备份文件校验和 `.sha256.txt` 生成：通过。

测试覆盖的是文件结构、字段、校验、定位和安装逻辑；脚本不会自动启动游戏，游戏内最终确认仍需通过 Steam 正常启动完成。

## 代码结构

`Unlock-Ace.py` 包含完整中文注释和文档字符串：

- 文件开头说明处理流程和 SaveGame 38 的关键二进制布局。
- 使用分节注释划分常量、二进制读取、属性标签、存档解析、修改范围验证、内存构造、存档定位、环境检查、备份/写入和命令行流程。
- 每个类与函数都有用途、输入/输出或安全约束说明。
- 关键行注释解释 FString 长度规则、UE 5.4+ 属性标签布局、`BoolProperty` 的 `0x10` 标记、SetProperty 计数、插入后的偏移换算、CRC 覆盖范围、原子写入和回滚策略。

## 联网与风险

- 只改本地 `Campaign.sav`；在线档案、在线进度和回放不变。
- ACE 是战役/Free Mission 难度，不是 ACE COMBAT ONLINE 的排位或对战难度。
- 不使用离线启动器、EAC 绕过、模组、驱动或内存修改。
- 无法保证发行商或反作弊对本地存档修改的账号政策风险为零；请自行评估。

## 免责声明

本项目是非官方粉丝工具，与 Bandai Namco Entertainment、Bandai Namco Aces 及其关联公司无关，也未获其认可或授权。ACE COMBAT 及相关名称、商标和游戏内容归其各自权利人所有。

请只对你拥有合法访问权的本地存档使用本工具，并自行确认使用行为符合游戏服务条款和所在地法律。因使用本工具产生的账号、数据或其它风险由使用者自行承担。

## 技术来源

- [RivaTesu/ac8-save-editor](https://github.com/RivaTesu/ac8-save-editor)：ACE 解锁字段、`UnlockAce()` 逻辑和 CRC 算法。
- [Ovek99/AC8SaveEditor](https://github.com/Ovek99/AC8SaveEditor)：`FeatureFlagMask` 与解锁规则激活方式。
- [RivaTesu issue #4](https://github.com/RivaTesu/ac8-save-editor/issues/4)：在线模式进度位于服务器，本地编辑器只操作战役数据。

## 文件清单

- `Unlock-Ace.py`：单文件自动脚本，无第三方依赖。
- `Run-Unlock-Ace.cmd`：可选的双击启动器。
- `README.md`：项目说明。
- `.gitignore`：忽略 Python 缓存、个人存档和自动备份。

> 本仓库不需要也不应包含任何个人游戏存档、Steam 账号数据或自动备份。请勿将 `Campaign.sav`、`OnlineAccount.sav`、`backup_ace_auto/` 等内容提交到公开仓库。
