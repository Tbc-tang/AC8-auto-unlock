<!-- LANGUAGE-SWITCHER:START -->
<p align="center">
  <a href="./README.md">简体中文</a> |
  <strong>English</strong>
</p>
<!-- LANGUAGE-SWITCHER:END -->

# ACE COMBAT 8 Auto Unlocker for ACE Difficulty

A Windows automation tool for local save files. It locates, validates, backs up, and unlocks ACE difficulty in ACE COMBAT 8, then recalculates the CRC-32 required by the game. The game version verified by this tool is Ver.1.02.000.

> Unofficial fan tool. Read the "Online Play and Risks" and "Disclaimer" sections below first.

## Features

- Automatically locates `Campaign.sav`, including the default path, Steam library paths, and a limited fallback search
- Validates the `GVAS` header, `LiveCampaignSaveGame` class, `SavedVersion = 38`, internal property blocks, and CRC-32
- Performs a read-only check for an already unlocked save; does not write again or re-add a notification flag that the game has already consumed
- Creates a backup, modifies the save, updates lengths and checksum, then re-parses and verifies the result
- Repairs partially unlocked states, supports `--dry-run` previews and an explicit save path
- Single-file Python script with no third-party dependencies

## Quick Start

Fully exit the game and Steam, temporarily disable Steam Cloud for ACE COMBAT 8, then run:

```powershell
python Unlock-Ace.py --confirm-cloud-disabled
```

The script will locate the save, validate its GVAS structure and CRC, check whether ACE is already unlocked, create a backup, write the ACE unlock state, update lengths and CRC, and re-parse the file for verification.

Preview without writing any file:

```powershell
python Unlock-Ace.py --dry-run
```

You can also double-click `Run-Unlock-Ace.cmd`; the window stays open at the end so you can read the output.

## Requirements

- Windows
- Python 3.10 or newer (tested with Python 3.15)
- No third-party Python packages
- Supports the current game `SaveGames` format: `SavedVersion = 38`, `LiveCampaignSaveGame`, and two `PackedData` property blocks
- If a future game update changes the save version or layout, the script refuses to modify the file rather than making assumptions

## What the Script Changes

For a locked save, the script writes three pieces of state:

1. Sets bit 1 (`AceDifficulty`) in `FeatureFlagMask`.
2. Sets `bIsActivated` to true for rule `1800001` in `UnlockData`.
3. Adds the `ELiveMenuMiscFlagID::NewAceDifficulty` notification flag to `MenuMiscFlags` if it is not already present.

It then updates:

- The element count and property size of `MenuMiscFlags` (only when the flag was appended)
- The array length and property size of `PackedData` (only when the flag was appended)
- `Checksum` using the game's algorithm: `zlib.crc32(PackedDataBytes, 0x41916EBD)`

The script does not modify `SavedDifficulty`, mission records, money, aircraft, weapons, parts, skins, medals, music, or other data. It also leaves `OnlineAccount.sav`, online caches, and replay files untouched.

If the save is already unlocked (`FeatureFlagMask` bit 1 is set and rule `1800001` is active), the script reports "already unlocked" and **does not write anything**, including the `NewAceDifficulty` flag that the game may have already consumed. The script is therefore safe to run repeatedly.

If the save is only partially unlocked (for example, the feature bit is set but the rule is inactive), the script repairs only the missing state and preserves everything else.

## Automatic Save Discovery

The script searches for `Campaign.sav` in this order:

1. `%LOCALAPPDATA%\BANDAI NAMCO Entertainment\ACE COMBAT 8\Saved\SaveGames\Campaign.sav`
2. Common Steam user-data, Proton compatibility-prefix, and Steam library candidates
3. User-supplied `--search-root` directories
4. If the default path is absent, limited searches under LocalAppData, Roaming AppData, Saved Games, and Documents for directories named `ACE COMBAT 8`

Only files that pass all of these checks are used:

- `GVAS` file header
- Class name `/Script/Live.LiveCampaignSaveGame`
- `SavedVersion = 38`
- Both property blocks inside `PackedData` can be parsed completely
- Stored `Checksum` matches the calculated CRC
- `FeatureFlagMask`, `UnlockData`, `MenuMiscFlags`, and `SavedDifficulty` are present

If several non-default candidates are valid, the most recently modified one is selected. You can also specify a file explicitly with `--save`.

## Options

| Option | Purpose |
|---|---|
| `--dry-run` | Validate and preview changes only; creates no backup and writes no files |
| `--confirm-cloud-disabled` | Confirms that Steam/the game are closed and Steam Cloud is temporarily disabled for this game; without this flag, a locked save is only reported, never written |
| `--save FILE` | Explicitly specify `Campaign.sav` and skip automatic discovery |
| `--search-root DIR` | Add an extra search root; may be repeated |
| `--list` | List discovered candidate saves and their status without modifying anything |
| `--allow-running` | Not recommended. Skips the `steam.exe`, `AceCombat8.exe`, `start_protected_game.exe`, and EasyAntiCheat process checks; does not remove the risk of Steam Cloud overwriting the file |

Examples:

```powershell
# Check only
python Unlock-Ace.py --dry-run

# Preview another backup save
python Unlock-Ace.py --save "D:\Backup\Campaign.sav" --dry-run

# Search an additional directory
python Unlock-Ace.py --search-root "D:\GameSaves" --dry-run

# List candidates
python Unlock-Ace.py --list
```

## Backup and Rollback

Before writing, the script creates the following files in the target `SaveGames` directory:

```text
backup_ace_auto\Campaign_YYYYMMDD_HHMMSS_pre-ace.sav
backup_ace_auto\Campaign_YYYYMMDD_HHMMSS_pre-ace.sav.sha256.txt
```

It leaves the game's own `Campaign.sav.bak` unchanged.

To roll back after installation:

1. Fully exit the game and Steam, and temporarily disable Steam Cloud for this game again.
2. Copy the relevant `*_pre-ace.sav` file from `backup_ace_auto` back to `SaveGames\Campaign.sav`.
3. Before starting the game, confirm that the file size and SHA-256 match the values in the accompanying `.sha256.txt` file.

## Steam Cloud Steps After Installation

A valid CRC and save layout do not guarantee that Steam Cloud will not restore the old save over it. Recommended order:

1. In the Steam Library, right-click ACE COMBAT 8, open Properties, select General, and temporarily disable Steam Cloud for this game.
2. Fully exit the game and Steam.
3. Run `python Unlock-Ace.py --confirm-cloud-disabled`.
4. Keep Steam Cloud disabled, launch the game normally through Steam, and check that ACE is selectable in Campaign or Free Mission difficulty selection.
5. Exit the game normally so it writes back the updated `Campaign.sav`. The game may consume the `NewAceDifficulty` notification flag and set `SavedDifficulty` to `Ace`; the ACE feature bit and rule remain active.
6. After confirming the result, re-enable Steam Cloud for the game. If Steam reports a cloud conflict, choose to upload/keep the newer local save rather than downloading the old remote copy.

## Verification Status

- A locked SaveGame 38 save: the script's output is byte-for-byte identical to a manually prepared unlocked save that was confirmed in-game.
- A save rewritten by the game after it was unlocked: recognized as already unlocked and left read-only; the consumed menu flag is not added again.
- Repeated runs: the second run writes nothing.
- Partial states: feature bit only, rule active only, or both unlock bits missing while the menu flag exists are all repaired to the same correct result.
- Corrupted `PackedData` or a bad CRC: rejected without modification.
- Missing `--confirm-cloud-disabled`: refuses to write.
- Steam, game, or EasyAntiCheat processes detected: stops before creating a backup or writing.
- `--allow-running`, `--save`, `--search-root`, default discovery, and fallback discovery: tested.
- Post-write verification, backup checksum verification, and `.sha256.txt` generation: tested.

These tests cover file structure, fields, checksum logic, discovery, and installation. The script never launches the game, so the final in-game confirmation must still be performed through a normal Steam launch.

## Code Structure

`Unlock-Ace.py` includes detailed Chinese comments and docstrings:

- The module header explains the full processing pipeline and the key binary layout of SaveGame 38.
- Section comments separate constants, binary reading, property tags, save parsing, change validation, in-memory construction, save discovery, environment checks, backup/write logic, and command-line handling.
- Classes and functions document their purpose, inputs/outputs, or safety constraints.
- Inline comments explain FString length rules, UE 5.4+ property tag layout, the `0x10` bit of `BoolProperty`, `SetProperty` counts, offset remapping after insertion, CRC coverage, atomic writes, and rollback behavior.

## Online Play and Risks

- Only the local `Campaign.sav` is modified. Online profile files, online progress, and replays are untouched.
- ACE is a Campaign and Free Mission difficulty, not a competitive or ranked ACE COMBAT ONLINE difficulty.
- The project uses no offline launcher, EAC bypass, mods, driver, or memory editor.
- No guarantee can be made that the publisher or anti-cheat will never take account action against local save modification. Assess that risk yourself.

## Disclaimer

This is an unofficial fan project. It is not affiliated with, endorsed by, or authorized by Bandai Namco Entertainment, Bandai Namco Aces, or their affiliates. ACE COMBAT and related names, trademarks, and game content belong to their respective owners.

Use this tool only with local save files you are legally entitled to access, and make sure your use complies with the game's terms of service and applicable law. You assume all account, data, and other risks associated with using this tool.

## Technical References

- [RivaTesu/ac8-save-editor](https://github.com/RivaTesu/ac8-save-editor): ACE unlock fields, `UnlockAce()` logic, and the CRC algorithm.
- [Ovek99/AC8SaveEditor](https://github.com/Ovek99/AC8SaveEditor): `FeatureFlagMask` and how unlock rules are activated.
- [RivaTesu issue #4](https://github.com/RivaTesu/ac8-save-editor/issues/4): online-mode progress is stored on the server, while the local editor works only with campaign data.

## Files

- `Unlock-Ace.py`: single-file automation script with no third-party dependencies.
- `Run-Unlock-Ace.cmd`: optional double-click launcher.
- `README.md`: Simplified Chinese documentation.
- `README.en.md`: English documentation.
- `.gitignore`: ignores Python caches, personal saves, and automatic backups.

> This repository does not need and should not contain personal game saves, Steam account data, or automatic backups. Do not commit `Campaign.sav`, `OnlineAccount.sav`, `backup_ace_auto/`, or similar files to a public repository.
