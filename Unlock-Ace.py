#!/usr/bin/env python3
"""ACE COMBAT 8 自动解锁 ACE 难度脚本。

脚本完成一条完整的本地存档处理流水线：
  1. 自动定位 Campaign.sav，并校验 GVAS 类名、存档版本、结构和 CRC-32。
  2. 检查 ACE 状态；已解锁则只报告，不写入。
  3. 未解锁时先在内存中构造完整的新文件，并在写入前验证修改范围。
  4. 备份原存档，原子替换文件，再重新读取并校验写入结果。

当前只支持本游戏 SaveGame 版本 38。该版本的几个关键格式如下：

  * 外层是标准 GVAS 存档，类名为 /Script/Live.LiveCampaignSaveGame。
    类名后的属性流以 None 结束，最后还有 4 个零字节。
  * 外层只有三个主要属性：SavedVersion、PackedData、Checksum。
  * PackedData 是一个 Byte 数组：先有一个 4 字节的数据长度，随后是真实的
    属性流。属性流由两个以 None 结束的属性块组成。
  * Checksum 是 PackedData 数据部分的 CRC-32，不包含前面的 4 字节长度，
    也不包含它自己的属性标签。
  * 属性标签使用 UE 5.4+ 的 PROPERTY_TAG_COMPLETE_TYPE_NAME 新格式。
  * BoolProperty 的值不放在 value 区，而由标签 flags 的 0x10 位表示。

脚本只使用 Python 标准库，不依赖游戏安装目录中的文件，也不会启动游戏。

常用方式：
    python Unlock-Ace.py --dry-run
    python Unlock-Ace.py --confirm-cloud-disabled
"""

from __future__ import annotations

# 仅使用 Python 标准库，避免用户额外安装依赖。
import argparse
import csv
import hashlib
import io
import os
import re
import shutil
import struct
import subprocess
import sys
import zlib
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Iterable
from uuid import uuid4


# ---------------------------------------------------------------------------
# 常量：游戏标识、存档路径、ACE 解锁字段与校验参数
# ---------------------------------------------------------------------------

# Steam 商店应用 ID。用于查找 Steam 兼容层目录，以及云同步的 remotecache.vdf。
APP_ID = "2288340"

# 游戏在 Windows 上的固定存档相对路径：
#   %LOCALAPPDATA%\BANDAI NAMCO Entertainment\ACE COMBAT 8\Saved\SaveGames
VENDOR_DIR = Path("BANDAI NAMCO Entertainment")
GAME_DIR = Path("ACE COMBAT 8")
SAVE_SUBDIR = VENDOR_DIR / GAME_DIR / "Saved" / "SaveGames"
SAVE_NAME = "Campaign.sav"

# 安装前备份存放于 SaveGames\backup_ace_auto，避免覆盖游戏自己的 .bak。
BACKUP_DIR_NAME = "backup_ace_auto"

# 受支持的存档版本与游戏使用的 CRC 初始参数。
# 该参数等价于使用多项式 0xEDB88320、初值 0xBE6E9142、结果异或 0xFFFFFFFF
# 的标准反射 CRC-32；Python 的 zlib.crc32(data, 0x41916EBD) 可直接得到游戏值。
SUPPORTED_SAVE_VERSION = 38
CRC_SEED = 0x41916EBD

# ACE 难度在存档里的三处落点：
#   1. FeatureFlagMask 的 bit 1 表示功能已解锁。
#   2. UnlockData 中的规则 1800001 标记该解锁条件已触发。
#   3. MenuMiscFlags 中的 NewAceDifficulty 是“新解锁”提示标记。
#      游戏消费该提示后会自行移除它，所以它不参与“是否已解锁”的判断。
ACE_FEATURE_BIT = 1
ACE_RULE_ID = 1800001
ACE_MENU_FLAG = "ELiveMenuMiscFlagID::NewAceDifficulty"

# 解锁相关的属性名。集中定义为常量，避免在解析与修改代码里散落字符串。
FEATURE_FLAG_NAME = "FeatureFlagMask"
UNLOCK_DATA_NAME = "UnlockData"
MENU_FLAGS_NAME = "MenuMiscFlags"

# 这些进程仍持有/可能回写存档。检测到它们时默认拒绝写入，避免文件被占用
# 或写入后立刻被运行中的游戏/Steam 云同步覆盖。
BLOCKED_PROCESS_NAMES = {
    "steam.exe",
    "acecombat8.exe",
    "start_protected_game.exe",
}


# ---------------------------------------------------------------------------
# 异常类型
# ---------------------------------------------------------------------------


class SaveFormatError(ValueError):
    """输入不是本脚本支持且结构有效的 ACE COMBAT 8 战役存档。"""


class UnlockError(RuntimeError):
    """修改、一致性检查或写入校验失败，不能安全地完成解锁。"""


# ---------------------------------------------------------------------------
# 二进制读取器与 UE 属性标签
# ---------------------------------------------------------------------------


class Reader:
    """按顺序读取 bytes 的小型游标。

    每个读取方法都会推进 offset；越界时立即抛出 SaveFormatError，而不是
    依赖后续解析碰巧失败。这样能在处理不可信/损坏存档时尽早停止。
    """

    def __init__(self, data: bytes, offset: int = 0) -> None:
        self.data = data
        self.offset = offset

    def take(self, count: int) -> bytes:
        """读取 count 字节并前移游标；负长度或越过文件末尾都视为格式错误。"""
        end = self.offset + count
        if count < 0 or end > len(self.data):
            raise SaveFormatError(
                f"读取越界：偏移 0x{self.offset:X}，请求 {count} 字节"
            )
        chunk = self.data[self.offset:end]
        self.offset = end
        return chunk

    def u8(self) -> int:
        """读取一个无符号字节。"""
        return self.take(1)[0]

    def u32(self) -> int:
        """读取小端 32 位无符号整数。"""
        return struct.unpack("<I", self.take(4))[0]

    def i32(self) -> int:
        """读取小端 32 位有符号整数。"""
        return struct.unpack("<i", self.take(4))[0]

    def fstring(self) -> str:
        """读取 Unreal 的 FString。

        编码规则：
          * 长度为 0：空字符串，后面没有字节。
          * 长度为正：ASCII/UTF-8 字节数（包含结尾 NUL）。
          * 长度为负：UTF-16LE 的代码单元数（包含结尾双 NUL）。

        本存档的属性名和枚举值都是 ASCII；仍实现 UTF-16 分支以正确处理
        可能出现的 UTF-16 字段。
        """
        length = self.i32()
        if length == 0:
            return ""
        if length > 0:
            # 正长度就是接下来的原始字节数，末尾一个字节是 NUL。
            raw = self.take(length)
            if raw[-1] != 0:
                raise SaveFormatError(
                    f"字符串没有以 NUL 结尾：0x{self.offset - length:X}"
                )
            try:
                return raw[:-1].decode("utf-8")
            except UnicodeDecodeError as exc:
                raise SaveFormatError("无效的 UTF-8 属性字符串") from exc
        # 负长度的绝对值是 UTF-16 代码单元数，每个单元 2 字节，末尾为双 NUL。
        raw = self.take(-length * 2)
        if raw[-2:] != b"\0\0":
            raise SaveFormatError("UTF-16 字符串没有以 NUL 结尾")
        return raw[:-2].decode("utf-16le", "replace")


def encode_fstring(value: str) -> bytes:
    """把 ASCII 属性/枚举字符串编码成 Unreal FString 的字节形式。

    这里只用于追加固定 ASCII 枚举值 NewAceDifficulty；若以后需要写入
    非 ASCII 文本，应补充 UTF-16 分支。
    """
    raw = value.encode("ascii") + b"\0"
    return struct.pack("<I", len(raw)) + raw


@dataclass
class Tag:
    """一个 UE 属性的轻量索引，不复制属性数据本身。

    字段含义：
      start        属性标签首个字节在文件中的绝对偏移
      name         属性名（例如 FeatureFlagMask）
      kind         类型树的文本表示（例如 UInt32Property）
      size         value 区的字节数
      size_offset  size 字段在文件中的偏移，修改长度时直接回写这里
      value_offset value 区在文件中的绝对起始偏移
      flags_offset 标签 flags 字节的偏移
      flags        标签 flags 的原始值（BoolProperty 的 0x10 位表示 True）
    """

    start: int
    name: str
    kind: str
    size: int
    size_offset: int
    value_offset: int
    flags_offset: int
    flags: int

    @property
    def end(self) -> int:
        """value 区结束位置（不包含在 end 本身）。"""
        return self.value_offset + self.size


def read_type_node(r: Reader, depth: int = 0) -> str:
    """读取 UE 5.4+ 的 FPropertyTypeName 递归树，并返回可读的类型文本。

    新格式的类型不是单个 FString，而是一个树形结构：

        FString Name
        uint32  InnerCount
        Node[InnerCount] Inner

    例如数组内结构体最终会形成类似
      ArrayProperty(StructProperty(LiveUnlockSaveData(/Script/Live)))
    的字符串，供后续分支判断和调试输出使用。

    对嵌套深度和子节点数设上限，避免损坏文件造成递归爆炸。
    """
    if depth > 32:
        raise SaveFormatError("属性类型嵌套过深")
    name = r.fstring()
    count = r.u32()
    if count > 64:
        raise SaveFormatError("属性类型包含异常多的子节点")
    children = [read_type_node(r, depth + 1) for _ in range(count)]
    if not children:
        return name
    return name + "(" + ",".join(children) + ")"


def read_tag(r: Reader) -> Tag | None:
    """读取一个属性标签；遇到 'None' 结束标记时返回 None。

    UE 5.4+ 的新标签布局（本存档实际使用的顺序）：

        FString             Name              属性名
        FPropertyTypeName   Type              递归类型树
        uint32              Size              value 区长度
        uint8               Flags             标签标志
        [uint32 ArrayIndex]                   仅 Flags & 0x01
        [FGuid  PropertyGuid]                 仅 Flags & 0x02
        bytes[Size]          Value

    几个必须注意的点：
      * Size 是 value 区的长度，不包含标签本身。
      * BoolProperty 的 Size 通常为 0；True/False 存在 Flags 的 0x10 位。
      * Flags 的 0x04 位表示还有扩展字段，本版本未使用；遇到就拒绝解析。
    """
    start = r.offset
    # 每个属性块都以一个名为 None 的 FString 结束，没有后续标签字段。
    name = r.fstring()
    if name == "None":
        return None

    # 类型信息在新版本里是递归树，而不是老 GVAS 里的单个 FString。
    kind = read_type_node(r)

    # 记录 size 与 flags 的偏移，后续修改长度或 BoolProperty 状态时无需重算。
    size_offset = r.offset
    size = r.u32()
    flags_offset = r.offset
    flags = r.u8()
    if flags & 0x04:
        raise SaveFormatError(f"属性 0x{start:X} 使用了不支持的扩展字段")
    if flags & 0x01:
        r.take(4)  # 存在 HasArrayIndex 标志时才有 4 字节数组下标
    if flags & 0x02:
        r.take(16)  # 存在 HasPropertyGuid 标志时才有 16 字节属性 GUID

    # value 区就是紧接着的 Size 字节；Reader 会检查它没有越过文件末尾。
    value_offset = r.offset
    r.take(size)
    return Tag(start, name, kind, size, size_offset, value_offset, flags_offset, flags)


@dataclass
class SaveLayout:
    """外层 GVAS 布局与 PackedData 内属性块的完整索引。

    packed 指向外层的 PackedData 属性标签。它的 value 区实际是：

        uint32 packed_count          Byte 数组元素个数
        bytes[packed_count]          PackedData 的真实属性流

    因此 packed_start 指向 PackedData 数据（不含计数）的第一个字节，
    packed_end 指向其结束位置；Checksum 标签紧跟在 packed_end 之后。

    blocks 是按出现顺序保存的两个属性块：
      blocks[0]：基础状态、UnlockData、资源、装备等；
      blocks[1]：战役进度、难度、任务、菜单功能位等。
    读取时保留块结构，是为了确保写入后仍与游戏生成的格式一致。
    """

    raw: bytes
    saved_version: int
    packed: Tag
    checksum: Tag
    checksum_stored: int
    packed_start: int
    packed_end: int
    packed_count: int
    blocks: list[list[Tag]]


@dataclass
class SaveState:
    """从存档中提取的解锁相关语义状态。

    这里只保存判断 ACE 是否需要修改所需的信息；其余字段在修改前后
    通过原始属性 payload 的逐字节比较来保证不变。
    """

    saved_version: int
    feature: int
    menu_flags: list[str]
    unlock: dict[int, bool]
    difficulty: str
    rule_count: int

    @property
    def ace_unlocked(self) -> bool:
        """只有“功能位已开”且“解锁规则已触发”才算真正解锁。

        NewAceDifficulty 只是新内容提示，游戏消费后会将其从 MenuMiscFlags
        删除，因此不能把它当作解锁判断条件，否则已解锁的存档会被误判。
        """
        return bool(
            self.feature & (1 << ACE_FEATURE_BIT)
            and self.unlock.get(ACE_RULE_ID, False)
        )


@dataclass
class Candidate:
    """一个候选存档路径及其只读校验结果。"""

    path: Path
    valid: bool
    error: str = ""
    size: int = 0
    mtime: float = 0.0
    state: SaveState | None = None


@dataclass
class UnlockBuild:
    """在内存中构造出的解锁结果，尚未写入磁盘。

    status 有两种取值：
      * "unlocked"：原文件已经解锁，result_data 与 original_data 相同；
      * "would-unlock"：result_data 是已通过校验的修改版，等待安装。
    """

    status: str
    original_data: bytes
    result_data: bytes
    before: SaveState
    after: SaveState
    changes: list[str]
    backup_path: Path | None = None


def parse_layout(data: bytes) -> SaveLayout:
    """解析并严格验证外层 GVAS 与 PackedData 内部的两个属性块。

    验证顺序刻意从外到内：
      1. 魔数、类名、属性结束标记和文件尾部；
      2. SavedVersion 是否为脚本支持的版本；
      3. PackedData 的计数是否与属性 Size 一致；
      4. Checksum 是否等于 PackedData 数据部分的实际 CRC-32；
      5. 能否完整走出两个 None 结尾的属性块。

    任何一步失败都会抛出 SaveFormatError，调用方据此拒绝写入。
    """
    # 最小合法文件远大于 64 字节；先检查长度和 GVAS 魔数。
    if len(data) < 64 or data[:4] != b"GVAS":
        raise SaveFormatError("不是 GVAS 存档")

    # 类路径是 ASCII FString。用已知后缀反推 FString 起点，随后仍会真正
    # 调用 fstring() 验证长度字段和类名，而不是仅凭子串命中就信任文件。
    marker = b"/Script/Live.LiveCampaignSaveGame\0"
    try:
        class_marker = data.index(marker)
    except ValueError as exc:
        raise SaveFormatError("不是 LiveCampaignSaveGame 战役存档") from exc
    r = Reader(data, class_marker - 4)
    if r.fstring() != "/Script/Live.LiveCampaignSaveGame":
        raise SaveFormatError("存档类名不匹配")
    # 类名 FString 之后在此版本中还有一个零字节，随后才开始第一个属性标签。
    if r.u8() != 0:
        raise SaveFormatError("存档类控制字节异常")

    # 外层属性顺序固定为 SavedVersion -> PackedData -> Checksum -> None。
    # SavedVersion 是普通 int32，不是属性块内的字段。
    saved_version_tag = read_tag(r)
    if (
        saved_version_tag is None
        or saved_version_tag.name != "SavedVersion"
        or saved_version_tag.kind != "IntProperty"
        or saved_version_tag.size != 4
    ):
        raise SaveFormatError("缺少 SavedVersion")
    saved_version = struct.unpack(
        "<i",
        data[saved_version_tag.value_offset:saved_version_tag.value_offset + 4],
    )[0]
    if saved_version != SUPPORTED_SAVE_VERSION:
        raise SaveFormatError(
            f"仅支持存档版本 {SUPPORTED_SAVE_VERSION}，此文件为 {saved_version}"
        )

    # PackedData 是新式属性标签中的 Byte 数组；其 value 区长度至少包含
    # 4 字节数组计数。实际数据长度由计数字段给出。
    packed = read_tag(r)
    if (
        packed is None
        or packed.name != "PackedData"
        or packed.kind != "ArrayProperty(ByteProperty)"
        or packed.size < 4
    ):
        raise SaveFormatError("缺少有效的 PackedData")
    checksum = read_tag(r)
    if (
        checksum is None
        or checksum.name != "Checksum"
        or checksum.kind != "UInt32Property"
        or checksum.size != 4
    ):
        raise SaveFormatError("缺少有效的 Checksum")
    if read_tag(r) is not None:
        raise SaveFormatError("属性结束标记异常")
    if r.offset != len(data) - 4 or data[-4:] != b"\0\0\0\0":
        raise SaveFormatError("存档结尾存在未识别数据")

    # PackedData 的 value 区前 4 字节是数组元素个数；真正的属性流从 +4 开始。
    # CRC 只覆盖这段真实数据，不覆盖计数字段，因此两者起点不同。
    packed_start = packed.value_offset + 4
    packed_end = packed.end
    packed_count = struct.unpack(
        "<I", data[packed.value_offset:packed_start]
    )[0]
    if packed_count != packed_end - packed_start:
        raise SaveFormatError("PackedData 长度与计数不一致")
    if checksum.start != packed_end:
        raise SaveFormatError("Checksum 没有紧跟在 PackedData 后面")

    # 读出存档内 Checksum，并用游戏同款 CRC 算法重新计算后比较。
    stored = struct.unpack(
        "<I", data[checksum.value_offset:checksum.value_offset + 4]
    )[0]
    calculated = zlib.crc32(data[packed_start:packed_end], CRC_SEED) & 0xFFFFFFFF
    if stored != calculated:
        raise SaveFormatError(
            f"CRC-32 校验失败：文件内 0x{stored:08X}，应为 0x{calculated:08X}"
        )

    # 从 packed_start 开始连续读取属性块。每个块都以 FString("None") 结束；
    # 出现下一个字节时继续解析下一块，直到恰好抵达 packed_end。
    pr = Reader(data, packed_start)
    blocks: list[list[Tag]] = []
    while pr.offset < packed_end:
        block: list[Tag] = []
        while True:
            tag = read_tag(pr)
            if tag is None:
                break
            block.append(tag)
        blocks.append(block)
    # 当前存档固定为两个块；版本或块数变化意味着游戏更新了序列化逻辑，
    # 这时必须停止，不能沿用旧偏移假设继续修改。
    if pr.offset != packed_end or len(blocks) != 2:
        raise SaveFormatError("PackedData 内部属性块布局与受支持版本不符")
    return SaveLayout(
        raw=data,
        saved_version=saved_version,
        packed=packed,
        checksum=checksum,
        checksum_stored=stored,
        packed_start=packed_start,
        packed_end=packed_end,
        packed_count=packed_count,
        blocks=blocks,
    )


def tags_by_name(layout: SaveLayout) -> dict[str, Tag]:
    """把两个属性块合并成“属性名 -> Tag”的索引，并拒绝重复属性名。

    修改逻辑只按名称定位少量字段，不依赖硬编码的绝对文件偏移；因此同一
    版本下即使游戏再次保存、文件长度变化，也能重新找到目标属性。
    """
    result: dict[str, Tag] = {}
    for block in layout.blocks:
        for tag in block:
            if tag.name in result:
                raise SaveFormatError(f"重复属性：{tag.name}")
            result[tag.name] = tag
    return result


def read_u32(data: bytes, offset: int) -> int:
    """从指定偏移读取一个小端 uint32。"""
    return struct.unpack("<I", data[offset:offset + 4])[0]


def parse_unlock_records(
    data: bytes, tag: Tag
) -> list[dict[str, object]]:
    """解析 UnlockData 数组中的全部解锁规则记录。

    布局：先是一个 uint32 记录数，随后每条记录都是一个以 None 结尾的
    属性块。当前每条记录含 ID、bIsActivated、ActionType 等字段。

    本脚本特别关心：
      * ID == 1800001 的 ACE 难度解锁规则；
      * bIsActivated 的布尔值。由于 BoolProperty 的 Size 为 0，True 不体现
        在 value 区，而体现在标签 flags 的 0x10 位。

    返回值保留每条记录中各字段的 Tag 索引，供解锁时直接修改 flags 字节。
    """
    expected_kind = (
        "ArrayProperty(StructProperty(LiveUnlockSaveData(/Script/Live)))"
    )
    if tag.kind != expected_kind:
        raise SaveFormatError("UnlockData 类型不受支持")
    count = read_u32(data, tag.value_offset)
    if count > 100_000:
        raise SaveFormatError("UnlockData 记录数异常")
    r = Reader(data, tag.value_offset + 4)
    records: list[dict[str, object]] = []
    seen_ids: set[int] = set()
    for _ in range(count):
        fields: dict[str, Tag] = {}
        while True:
            field = read_tag(r)
            if field is None:
                break
            if field.name in fields:
                raise SaveFormatError(f"UnlockData 内重复字段：{field.name}")
            fields[field.name] = field
        for required in ("ID", "bIsActivated", "ActionType"):
            if required not in fields:
                raise SaveFormatError(f"UnlockData 记录缺少 {required}")
        id_tag = fields["ID"]
        flag_tag = fields["bIsActivated"]
        if id_tag.kind != "UInt32Property" or id_tag.size != 4:
            raise SaveFormatError("UnlockData.ID 类型不受支持")
        if flag_tag.kind != "BoolProperty" or flag_tag.size != 0:
            raise SaveFormatError("UnlockData.bIsActivated 类型不受支持")
        record_id = read_u32(data, id_tag.value_offset)
        if record_id in seen_ids:
            raise SaveFormatError(f"UnlockData 中存在重复规则 {record_id}")
        seen_ids.add(record_id)
        records.append(
            {
                "ID": record_id,
                # 0x10 = UE 的 BoolTrue 标志；其他 flags 位原样保留。
                "activated": bool(flag_tag.flags & 0x10),
                "tags": fields,
            }
        )
    # 解析恰好消费完该属性的 value 区，防止记录数与 Size 不符时漏读/多读。
    if r.offset != tag.end:
        raise SaveFormatError("UnlockData 长度与内容不一致")
    return records


def parse_enum_set(data: bytes, tag: Tag) -> list[str]:
    """解析 MenuMiscFlags 这类 TSet<Enum> 属性。

    SetProperty 的 value 区格式：

        uint32 RemovedCount          已移除元素数量（本存档为 0）
        uint32 Count                 有效元素数量
        FString[Count]               枚举值字符串

    本脚本只会追加元素，不支持 RemovedCount != 0 的集合，因为那会要求
    同步理解并维护删除集，容易破坏本版本未涉及的数据。
    """
    if tag.kind != (
        "SetProperty(EnumProperty(ELiveMenuMiscFlagID(/Script/Live),ByteProperty))"
    ):
        raise SaveFormatError("MenuMiscFlags 类型不受支持")
    removed = read_u32(data, tag.value_offset)
    count = read_u32(data, tag.value_offset + 4)
    if removed != 0:
        raise SaveFormatError("MenuMiscFlags 含有不支持的已删除项")
    if count > 10_000:
        raise SaveFormatError("MenuMiscFlags 条目数异常")
    r = Reader(data, tag.value_offset + 8)
    values = [r.fstring() for _ in range(count)]
    if r.offset != tag.end:
        raise SaveFormatError("MenuMiscFlags 长度与内容不一致")
    return values


def inspect_save(data: bytes) -> tuple[SaveLayout, SaveState]:
    """解析存档并提取 ACE 解锁判断所需的状态，同时验证 CRC 与结构。"""
    layout = parse_layout(data)
    tags = tags_by_name(layout)
    # 这些字段都是修改/判断的最小依赖；缺失任何一个都说明不是预期版本。
    for required in (FEATURE_FLAG_NAME, UNLOCK_DATA_NAME, MENU_FLAGS_NAME):
        if required not in tags:
            raise SaveFormatError(f"缺少字段 {required}")
    feature_tag = tags[FEATURE_FLAG_NAME]
    if feature_tag.kind != "UInt32Property" or feature_tag.size != 4:
        raise SaveFormatError("FeatureFlagMask 类型不受支持")
    difficulty_tag = tags.get("SavedDifficulty")
    if difficulty_tag is None:
        raise SaveFormatError("缺少 SavedDifficulty")
    # 仅读取用于“保持不变”的校验，不参与解锁判断。
    difficulty = Reader(data, difficulty_tag.value_offset).fstring()
    records = parse_unlock_records(data, tags[UNLOCK_DATA_NAME])
    # 规则 ID 唯一性已在 parse_unlock_records 中检查，这里可安全建字典。
    unlock = {int(rec["ID"]): bool(rec["activated"]) for rec in records}
    menu_flags = parse_enum_set(data, tags[MENU_FLAGS_NAME])
    state = SaveState(
        saved_version=layout.saved_version,
        feature=read_u32(data, feature_tag.value_offset),
        menu_flags=menu_flags,
        unlock=unlock,
        difficulty=difficulty,
        rule_count=len(records),
    )
    return layout, state


# ---------------------------------------------------------------------------
# 修改范围验证：保证除 ACE 解锁相关字段外，其他数据逐字节不变
# ---------------------------------------------------------------------------


def _same_payload(old_data: bytes, old: Tag, new_data: bytes, new: Tag) -> bool:
    """比较两个属性标签的类型、长度和完整 value 区是否完全相同。"""
    return (
        old.kind == new.kind
        and old.size == new.size
        and old_data[old.value_offset:old.end] == new_data[new.value_offset:new.end]
    )


def _validate_transition(
    original_data: bytes,
    original_layout: SaveLayout,
    original_state: SaveState,
    result_data: bytes,
    result_layout: SaveLayout,
    result_state: SaveState,
    menu_flag_was_present: bool,
) -> None:
    """验证修改前后的存档只发生了预期变化。

    这是写入磁盘前最后一道、也是最严格的一道保险。检查内容：
      * 文件头、SavedVersion、结束标记和尾部字节未变；
      * 除 FeatureFlagMask / UnlockData / MenuMiscFlags 外，所有属性的
        value 区逐字节相同；
      * FeatureFlagMask 除 bit 1 外其他位不变，且 bit 1 必须开启；
      * 只有规则 1800001 可以改变状态，其余规则必须保持原值；
      * SavedDifficulty 不变；
      * 已有通知标记时不能改动菜单集合；追加时只能在末尾增加目标标记。

    任何检查失败都抛出 UnlockError，调用方会在写入前终止。
    """
    # 版本号是最基本的兼容性保证，任何变化都意味着不能继续使用本逻辑。
    if result_state.saved_version != original_state.saved_version:
        raise UnlockError("内部错误：SavedVersion 被改动")
    # PackedData 的 size 字段之前的字节应完全一致。这里的切片止于 size_offset，
    # 因此允许 size 字段本身因菜单标记增长而变化。
    if (
        result_data[:original_layout.packed.size_offset]
        != original_data[:original_layout.packed.size_offset]
    ):
        raise UnlockError("内部错误：文件头或 SavedVersion 被改动")
    # Checksum 后的 None 结束标记和 4 个零字节必须原样保留。Checksum 的 value
    # 区长度在修改中可能变化，因此比较从各自 Checksum value 结束之后开始。
    if (
        result_data[result_layout.checksum.value_offset + 4:]
        != original_data[original_layout.checksum.value_offset + 4:]
    ):
        raise UnlockError("内部错误：结束标记或尾部数据被改动")
    old_tags = tags_by_name(original_layout)
    new_tags = tags_by_name(result_layout)
    if set(old_tags) != set(new_tags):
        raise UnlockError("内部错误：属性集合发生变化")

    # 只允许这三个属性的 payload 发生变化；其他属性必须逐字节相同。
    allowed = {FEATURE_FLAG_NAME, UNLOCK_DATA_NAME, MENU_FLAGS_NAME}
    for name in old_tags.keys() - allowed:
        if not _same_payload(
            original_data, old_tags[name], result_data, new_tags[name]
        ):
            raise UnlockError(f"内部错误：未预期地改动了属性 {name}")

    # 检查功能位：先清掉 ACE 位再比较其余位，确保没有误改其他功能；然后
    # 确认 ACE 位处于开启状态。
    if (
        result_state.feature & ~(1 << ACE_FEATURE_BIT)
    ) != (
        original_state.feature & ~(1 << ACE_FEATURE_BIT)
    ):
        raise UnlockError("内部错误：FeatureFlagMask 的其他位发生变化")
    if not (result_state.feature & (1 << ACE_FEATURE_BIT)):
        raise UnlockError("内部错误：ACE 功能位没有开启")

    # 检查 UnlockData：规则 ID 集合不能增减，且只有 ACE 规则允许由关变开。
    if set(result_state.unlock) != set(original_state.unlock):
        raise UnlockError("内部错误：解锁规则集合发生变化")
    for rule_id, was_active in original_state.unlock.items():
        expected = True if rule_id == ACE_RULE_ID else was_active
        if result_state.unlock[rule_id] != expected:
            raise UnlockError(f"内部错误：规则 {rule_id} 状态变化不符合预期")

    # 当前选择的难度由玩家在游戏里设置，本脚本不应代替玩家修改。
    if result_state.difficulty != original_state.difficulty:
        raise UnlockError("内部错误：SavedDifficulty 被改动")

    # MenuMiscFlags 的预期变化只有两种：
    #   * 原来已有 NewAceDifficulty：集合必须完全不变；
    #   * 原来没有：只允许在原来列表的末尾追加一个 NewAceDifficulty。
    if menu_flag_was_present:
        if result_state.menu_flags != original_state.menu_flags:
            raise UnlockError("内部错误：MenuMiscFlags 被改动")
    elif result_state.menu_flags != original_state.menu_flags + [ACE_MENU_FLAG]:
        raise UnlockError("内部错误：NewAceDifficulty 菜单标记未正确追加")


def build_unlocked(data: bytes) -> UnlockBuild:
    """在内存中构造 ACE 解锁版存档，不进行任何磁盘写入。

    修改分三种情况：
      1. 已解锁：原样返回，status="unlocked"；
      2. 未解锁且有缺失字段：只补缺失的功能位/规则/通知标记；
      3. 首次解锁：开启 bit 1、激活规则 1800001，并追加通知标记。

    追加菜单标记会改变文件长度，因此必须共同维护：
      * MenuMiscFlags 的必要元素计数与属性 Size；
      * PackedData 的 Byte 数组长度与属性 Size；
      * 插入点之后所有绝对偏移（通过 mapped() 统一换算）；
      * 覆盖 PackedData 原始字节的 CRC-32。
    """
    layout, before = inspect_save(data)

    # 已解锁时直接返回原数据。注意：不能在这时重新追加 NewAceDifficulty，
    # 因为游戏在玩家第一次进入菜单后可能已经将其消费并删除。
    if before.ace_unlocked:
        return UnlockBuild(
            status="unlocked",
            original_data=data,
            result_data=data,
            before=before,
            after=before,
            changes=[],
        )

    tags = tags_by_name(layout)
    feature_tag = tags[FEATURE_FLAG_NAME]
    menu_tag = tags[MENU_FLAGS_NAME]
    unlock_tag = tags[UNLOCK_DATA_NAME]
    records = parse_unlock_records(data, unlock_tag)
    # 按 ID 找到 ACE 规则记录；每条记录的 tags 字典保存了 bIsActivated 标签
    # 的 flags_offset，后续只需翻转那一个字节的 0x10 位。
    target = next((r for r in records if r["ID"] == ACE_RULE_ID), None)
    if target is None:
        raise UnlockError(f"UnlockData 中找不到 ACE 规则 {ACE_RULE_ID}")
    record_tags = target["tags"]
    assert isinstance(record_tags, dict)
    rule_flag_tag = record_tags["bIsActivated"]
    assert isinstance(rule_flag_tag, Tag)
    rule_was_active = bool(target["activated"])

    # 通知标记可能已被游戏消耗，也可能因之前的手工修改而仍存在。只有缺失时
    # 才需要向 SetProperty 的 value 区末尾追加一个 FString；追加长度为 delta。
    menu_flag_was_present = ACE_MENU_FLAG in before.menu_flags
    flag_bytes = b"" if menu_flag_was_present else encode_fstring(ACE_MENU_FLAG)
    delta = len(flag_bytes)
    # 插入点就是 MenuMiscFlags value 区的结束位置。若无需追加，delta=0 且
    # insert_at 设为文件长度，后续 mapped() 不做任何偏移换算。
    insert_at = menu_tag.end if delta else len(data)
    # 在原始 bytes 的副本中直接插入整个 FString（长度前缀 + ASCII + NUL）。
    new = bytearray(data[:insert_at] + flag_bytes + data[insert_at:])

    def mapped(offset: int) -> int:
        """把“原始文件偏移”换算成“插入 flag_bytes 后的新偏移”。"""
        if delta and offset >= insert_at:
            return offset + delta
        return offset

    changes: list[str] = []

    # 1) 开启 FeatureFlagMask 的 ACE 位。用按位或写入 uint32，保留其他功能位。
    if not (before.feature & (1 << ACE_FEATURE_BIT)):
        struct.pack_into(
            "<I",
            new,
            mapped(feature_tag.value_offset),
            before.feature | (1 << ACE_FEATURE_BIT),
        )
        changes.append("开启 FeatureFlagMask 的 AceDifficulty 位（bit 1）")

    # 2) 激活 UnlockData 规则。BoolProperty 无 payload，值存放在 flags 字节中；
    #    0x10 是 UE 的 BoolTrue 位。用按位或，保留 flags 的其他标志。
    rule_offset = mapped(rule_flag_tag.flags_offset)
    if not (new[rule_offset] & 0x10):
        new[rule_offset] |= 0x10
        changes.append(f"激活 UnlockData 解锁规则 {ACE_RULE_ID}")
    if not rule_was_active and not (new[rule_offset] & 0x10):
        raise UnlockError("内部错误：解锁规则未激活")

    # 3) 若追加了菜单标记，则修正所有受影响的长度/计数字段。
    #    注意这些字段都位于插入点之前，因此直接使用原始偏移即可：
    #      MenuMiscFlags.value + 4  -> Count（+0 处是 RemovedCount）
    #      MenuMiscFlags.size_offset -> 属性 value 长度
    #      PackedData.size_offset    -> 外层 Byte 数组 value 长度
    #      PackedData.value_offset   -> 外层 Byte 数组元素个数
    if delta:
        old_menu_count = read_u32(data, menu_tag.value_offset + 4)
        if old_menu_count != len(before.menu_flags):
            raise UnlockError("内部错误：MenuMiscFlags 计数不一致")
        struct.pack_into("<I", new, menu_tag.value_offset + 4, old_menu_count + 1)
        struct.pack_into("<I", new, menu_tag.size_offset, menu_tag.size + delta)
        struct.pack_into(
            "<I", new, layout.packed.size_offset, layout.packed.size + delta
        )
        struct.pack_into(
            "<I", new, layout.packed.value_offset, layout.packed_count + delta
        )
        changes.append(f"追加菜单通知标记 {ACE_MENU_FLAG}")

    # 4) 重算 CRC。必须对插入后的 PackedData 数据区（不含 4 字节计数）计算；
    #    若发生了插入，PackedData 数据区终点也要增加 delta。
    crc = zlib.crc32(
        bytes(new[layout.packed_start:layout.packed_end + delta]), CRC_SEED
    ) & 0xFFFFFFFF
    # Checksum 标签位于 MenuMiscFlags 之后，因此写入位置要经过 mapped() 换算。
    struct.pack_into(
        "<I", new, mapped(layout.checksum.value_offset), crc
    )
    result = bytes(new)
    if not changes:
        raise UnlockError("内部错误：未解锁状态却没有可执行的修改")

    # 重新解析最终字节，而不是只信任上面的手工计数；再用 _validate_transition
    # 证明改动严格限定于预期字段。只有这两步都通过，才把结果交给安装流程。
    result_layout, after = inspect_save(result)
    _validate_transition(
        data,
        layout,
        before,
        result,
        result_layout,
        after,
        menu_flag_was_present,
    )
    if not after.ace_unlocked:
        raise UnlockError("内部错误：修改后的存档仍未解锁 ACE")
    return UnlockBuild(
        status="would-unlock",
        original_data=data,
        result_data=result,
        before=before,
        after=after,
        changes=changes,
    )


# ---------------------------------------------------------------------------
# 文件检查、存档定位与候选筛选
# ---------------------------------------------------------------------------


def _sha256(data: bytes) -> str:
    """返回字节串的 SHA-256 十六进制摘要（备份和写入校验使用）。"""
    return hashlib.sha256(data).hexdigest()


def inspect_file(path: Path) -> Candidate:
    """只读检查一个候选文件，把格式/IO 错误包装成 Candidate 对象。"""
    try:
        stat = path.stat()
        data = path.read_bytes()
        _layout, state = inspect_save(data)
        return Candidate(
            path=path.resolve(),
            valid=True,
            size=stat.st_size,
            mtime=stat.st_mtime,
            state=state,
        )
    except (OSError, SaveFormatError) as exc:
        return Candidate(
            path=path.resolve(),
            valid=False,
            error=str(exc),
        )


def _env_dir(name: str) -> Path | None:
    """读取环境变量；未设置时返回 None，而不是空字符串路径。"""
    value = os.environ.get(name)
    return Path(value).expanduser() if value else None


def _local_app_data() -> Path:
    r"""取得当前用户的 LocalAppData 目录。

    优先使用 Windows 的 LOCALAPPDATA 环境变量（也便于自动化测试指定隔离
    目录）；若在非典型环境未设置，则回退到 USERPROFILE\AppData\Local。
    """
    value = _env_dir("LOCALAPPDATA")
    if value:
        return value
    profile = _env_dir("USERPROFILE") or Path.home()
    return profile / "AppData" / "Local"


def _user_profile() -> Path:
    """取得当前用户主目录，供 Documents/Saved Games 回退搜索使用。"""
    return _env_dir("USERPROFILE") or Path.home()


def _is_game_save_path(path: Path) -> bool:
    r"""判断一个路径是否位于“...\ACE COMBAT 8\Saved\SaveGames\Campaign.sav”。

    回退遍历目录时可能遇到别的项目、下载包或工作区副本。这里要求路径的
    后三级目录必须是 Saved\SaveGames\Campaign.sav，且路径中出现游戏目录名，
    以避免把普通备份文件误当成游戏正在使用的存档。
    """
    try:
        resolved = path.resolve()
    except OSError:
        return False
    parts = [part.casefold() for part in resolved.parts]
    return (
        resolved.name.casefold() == SAVE_NAME.casefold()
        and resolved.parent.name.casefold() == "savegames"
        and resolved.parent.parent.name.casefold() == "saved"
        and any(GAME_DIR.name.casefold() in part for part in parts)
    )


def _steam_libraries() -> list[Path]:
    """收集 Steam 根目录及 libraryfolders.vdf 中登记的所有库目录。

    只用于定位可能的存档和云同步缓存；即使注册表/环境变量不可用或某些
    目录无权限，也会静默跳过，不影响默认 LocalAppData 路径的优先查找。
    """
    steam_roots: list[Path] = []
    # 1) 常见默认安装目录（32 位与 64 位 Program Files）。
    for env_name in ("ProgramFiles(x86)", "ProgramFiles"):
        root = _env_dir(env_name)
        if root:
            steam_roots.append(root / "Steam")
    # 2) 其他盘符上最常见的 Steam / SteamLibrary 目录。
    for letter in "CDEFGHIJKLMNOPQRSTUVWXYZ":
        drive = Path(f"{letter}:/")
        if drive.exists():
            steam_roots.extend((drive / "Steam", drive / "SteamLibrary"))
    # 3) 注册表中登记的 Steam 安装路径（仅在 Windows 上可用）。
    try:
        import winreg

        for hive, key_name, value_name in (
            (winreg.HKEY_CURRENT_USER, r"Software\Valve\Steam", "SteamPath"),
            (
                winreg.HKEY_LOCAL_MACHINE,
                r"SOFTWARE\WOW6432Node\Valve\Steam",
                "InstallPath",
            ),
            (winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\Valve\Steam", "InstallPath"),
        ):
            try:
                with winreg.OpenKey(hive, key_name) as key:
                    value, _kind = winreg.QueryValueEx(key, value_name)
                if isinstance(value, str) and value:
                    steam_roots.append(Path(value))
            except OSError:
                pass
    except ImportError:
        pass

    libraries: list[Path] = []
    seen_roots: set[str] = set()
    for root in steam_roots:
        # 用解析后的不区分大小写路径去重，防止同一目录被扫描多次。
        try:
            root_key = str(root.resolve()).casefold()
        except OSError:
            root_key = str(root).casefold()
        if root_key in seen_roots or not root.is_dir():
            continue
        seen_roots.add(root_key)
        libraries.append(root)
        vdf = root / "steamapps" / "libraryfolders.vdf"
        try:
            text = vdf.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        # libraryfolders.vdf 是键值文本；只提取 "path" "..." 的路径字段。
        # VDF 中的反斜杠写成 \\，读出来后还原成单个反斜杠。
        for raw_path in re.findall(r'"path"\s+"([^"]+)"', text):
            value = raw_path.replace("\\\\", "\\")
            library = Path(value)
            try:
                library_key = str(library.resolve()).casefold()
            except OSError:
                library_key = str(library).casefold()
            if library_key not in seen_roots and library.is_dir():
                seen_roots.add(library_key)
                libraries.append(library)
    return libraries


def _walk_for_savegames(root: Path, depth_limit: int = 7) -> Iterable[Path]:
    r"""在指定根目录下有限深度地查找游戏目录及其 SaveGames\Campaign.sav。

    采用自顶向下的 os.walk，并就地剪枝：
      * 限制深度，避免扫描整个用户目录；
      * 跳过 node_modules、.git、缓存等明显无关的大目录；
      * 命中名为 ACE COMBAT 8 的目录后，只检查其标准子路径并停止向下，
        不继续遍历游戏目录（其中通常包含体积很大的安装内容）。
    """
    if not root.is_dir():
        return
    root = root.resolve()
    # 这些目录通常很大且不可能是游戏保存位置，直接跳过以控制搜索时间。
    prune = {
        "node_modules",
        ".git",
        ".hg",
        ".svn",
        "__pycache__",
        ".venv",
        "venv",
        "cache",
        "cache2",
        "temp",
        "tmp",
        "crashdumps",
        "microsoft",
        "packages",
        "google",
        "mozilla",
    }
    for dirpath, dirnames, _filenames in os.walk(root, topdown=True, onerror=lambda _e: None):
        current = Path(dirpath)
        try:
            depth = len(current.relative_to(root).parts)
        except ValueError:
            dirnames[:] = []
            continue
        if depth >= depth_limit:
            dirnames[:] = []
        dirnames[:] = [
            d for d in dirnames if d.casefold() not in prune
        ]
        # 只认目录名，不接受任意 Campaign.sav；随后由校验器确认内容。
        if current.name.casefold() == GAME_DIR.name.casefold():
            candidate = current / "Saved" / "SaveGames" / SAVE_NAME
            if candidate.is_file():
                yield candidate.resolve()
            # 已经到游戏根目录，不必继续深入它的子目录。
            dirnames[:] = []


def _steam_direct_candidates() -> list[Path]:
    r"""列出 Steam 库中与本游戏有关的常见存档候选路径。

    包括：
      * Proton 兼容层前缀中的 Windows 用户 AppData 路径；
      * 游戏安装目录内可能存在的 Saved 路径；
      * Steam userdata\<账号>\<appid>\remote 路径。

    这些路径大多并不存在；discover_candidates 最终只加入真实存在的文件。
    """
    result: list[Path] = []
    for library in _steam_libraries():
        result.append(
            library
            / "steamapps"
            / "compatdata"
            / APP_ID
            / "pfx"
            / "drive_c"
            / "users"
            / "steamuser"
            / "AppData"
            / "Local"
            / SAVE_SUBDIR
            / SAVE_NAME
        )
        result.append(
            library / "steamapps" / "common" / "ACE COMBAT 8" / "Saved" / "SaveGames" / SAVE_NAME
        )
        userdata = library / "userdata"
        if userdata.is_dir():
            for account_dir in userdata.iterdir():
                if account_dir.is_dir():
                    result.append(account_dir / APP_ID / "remote" / "Saved" / "SaveGames" / SAVE_NAME)
    return result


def default_save_path() -> Path:
    r"""标准 Windows 存档位置：
    %LOCALAPPDATA%\BANDAI NAMCO Entertainment\ACE COMBAT 8\Saved\SaveGames\Campaign.sav
    """
    return (_local_app_data() / SAVE_SUBDIR / SAVE_NAME).resolve()


def discover_candidates(extra_roots: Iterable[Path] = ()) -> list[Path]:
    """按“默认位置优先、再备用位置、最后有限深度搜索”的顺序找候选存档。

    设计目的：绝大多数用户的标准路径可以直接命中，此时不做任何递归扫描；
    默认路径不存在时才尝试常见直接路径和搜索根目录。显式给出的 --search-root
    会在回退搜索前处理，便于排查非标准安装/迁移过的存档。
    """
    found: list[Path] = []
    seen: set[str] = set()

    def add(path: Path) -> None:
        """加入规范化的真实文件路径；去重且忽略不存在/不可解析的路径。"""
        try:
            resolved = path.resolve()
        except OSError:
            return
        key = str(resolved).casefold()
        if key not in seen and resolved.is_file():
            seen.add(key)
            found.append(resolved)

    # 最快路径：标准位置存在就直接采用它，不再搜索其他目录。
    primary = default_save_path()
    if primary.is_file():
        return [primary]

    # 标准位置不存在时，先尝试少数无需递归的常见目录。
    profile = _user_profile()
    quick_dirs = []
    for env_name in ("LOCALAPPDATA", "APPDATA"):
        base = _env_dir(env_name)
        if base:
            quick_dirs.append(base / SAVE_SUBDIR)
    quick_dirs.extend(
        [
            profile / "Saved Games" / SAVE_SUBDIR,
            profile / "Documents" / SAVE_SUBDIR,
        ]
    )
    for directory in quick_dirs:
        add(directory / SAVE_NAME)

    for candidate in _steam_direct_candidates():
        add(candidate)

    # 用户显式给出的搜索根可以是文件，也可以是目录；目录下会按结构查找
    # 名为 ACE COMBAT 8 的游戏目录。
    for root in extra_roots:
        root = root.expanduser()
        if root.is_file() and root.name.casefold() == SAVE_NAME.casefold():
            add(root)
        elif root.is_dir():
            add(root / SAVE_NAME)
            for candidate in _walk_for_savegames(root):
                add(candidate)

    # 最后才做范围有限的回退递归；只保留符合 Saved\SaveGames\Campaign.sav
    # 目录层级并且属于 ACE COMBAT 8 的路径。
    if not found:
        roots = [
            _local_app_data(),
            _env_dir("APPDATA"),
            profile / "Saved Games",
            profile / "Documents",
        ]
        for root in roots:
            if root:
                for candidate in _walk_for_savegames(root):
                    if _is_game_save_path(candidate):
                        add(candidate)
    return found


def choose_candidate(
    path: Path | None, extra_roots: Iterable[Path]
) -> tuple[Path, list[Candidate]]:
    """根据 --save 或自动发现结果选出最终要处理的存档。

    返回 (选中路径, 所有被检查的候选结果)。规则：
      * 显式 --save：只检查并采用该文件，校验失败立即报错；
      * 默认位置存在：必须采用默认位置的存档，若它损坏则直接报错，不会
        悄悄改去修改另一份备份；
      * 默认位置不存在：在找到的有效候选中选择最近修改的一个。
    """
    # 显式指定的路径绕过自动搜索，但仍要经过同样的严格解析与 CRC 校验。
    if path is not None:
        resolved = path.expanduser().resolve()
        if not resolved.is_file():
            raise SaveFormatError(f"指定的存档不存在：{resolved}")
        candidate = inspect_file(resolved)
        if not candidate.valid:
            raise SaveFormatError(f"无法读取或校验 {resolved}：{candidate.error}")
        return resolved, [candidate]

    primary = default_save_path()
    raw_candidates = discover_candidates(extra_roots)
    if not raw_candidates:
        raise SaveFormatError(
            "没有找到 Campaign.sav。可以退出游戏后重试，或用 --save 指定文件。"
        )
    inspected = [inspect_file(p) for p in raw_candidates]
    valid = [c for c in inspected if c.valid]

    # 默认位置的文件一旦存在，它就是玩家正在使用的存档。即使校验失败也
    # 明确报错，而不是退而求其次使用其他位置的旧备份。
    if primary.is_file():
        primary_candidate = next(
            (c for c in inspected if c.path == primary), inspect_file(primary)
        )
        if not primary_candidate.valid:
            raise SaveFormatError(
            f"默认位置的存档校验失败：{primary_candidate.error}"
            )
        return primary, inspected

    # 非默认位置没有“正在使用文件”的强语义，只能在全部无效时报错；
    # 多个有效候选时选最近修改的，并让调用方在输出中看到所有候选。
    if not valid:
        details = "; ".join(
            f"{c.path.name}: {c.error}" for c in inspected[:4]
        )
        raise SaveFormatError(f"找到的 Campaign.sav 均无法通过校验：{details}")
    if len(valid) > 1:
        valid.sort(key=lambda c: c.mtime, reverse=True)
    return valid[0].path, inspected


# ---------------------------------------------------------------------------
# 运行环境检查：相关进程与 Steam 云缓存
# ---------------------------------------------------------------------------


def _relevant_running_processes() -> list[str]:
    """返回正在运行的 Steam/游戏/反作弊进程名（仅 Windows）。

    使用系统自带的 tasklist，避免引入 psutil 这类第三方依赖；按 CSV 解析，
    因而能正确处理带空格的进程名。查询失败时返回空列表并让主流程继续——
    这里只是额外的防误写保护，真正兜底的是后续的结构与哈希校验。
    """
    if os.name != "nt":
        return []
    try:
        completed = subprocess.run(
            ["tasklist", "/FO", "CSV", "/NH"],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=15,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            check=False,
        )
        # Windows 的 tasklist 输出使用系统 ANSI/OEM 代码页，mbcs 可正确解码。
        text = completed.stdout.decode("mbcs", "replace")
    except (OSError, subprocess.SubprocessError):
        return []
    result: list[str] = []
    for row in csv.reader(io.StringIO(text)):
        if not row:
            continue
        name = row[0].strip().casefold()
        if (
            name in BLOCKED_PROCESS_NAMES
            or name.startswith("easyanticheat")
        ):
            # 使用原始进程名显示，方便用户知道应关闭哪个进程。
            result.append(row[0].strip())
    return sorted(set(result))


def _steam_cloud_cache_files() -> list[Path]:
    """查找是否存在该游戏的 Steam 云同步缓存记录 remotecache.vdf。

    文件存在说明此存档曾被 Steam 云跟踪；脚本无法可靠读取“该游戏当前是否
    关闭了云同步”的 UI 设置，所以只输出提示，真正的确认由
    --confirm-cloud-disabled 参数完成。
    """
    result: list[Path] = []
    for library in _steam_libraries():
        userdata = library / "userdata"
        if not userdata.is_dir():
            continue
        for account in userdata.iterdir():
            cache = account / APP_ID / "remotecache.vdf"
            if cache.is_file():
                result.append(cache)
    return result


def describe_state(state: SaveState) -> str:
    """把关键状态格式化成单行摘要，供定位和最终结果输出使用。"""
    return (
        f"FeatureFlagMask=0x{state.feature:08X}，"
        f"ACE 功能位={'开' if state.feature & (1 << ACE_FEATURE_BIT) else '关'}，"
        f"规则 {ACE_RULE_ID}={'已激活' if state.unlock.get(ACE_RULE_ID) else '未激活'}，"
        f"SavedDifficulty={state.difficulty}"
    )


def print_candidate(candidate: Candidate) -> None:
    """以统一格式打印一个候选文件的有效性、解锁状态和路径。"""
    if candidate.valid:
        assert candidate.state is not None
        status = "已解锁" if candidate.state.ace_unlocked else "未解锁"
        print(
            f"  有效  [{status}]  大小 {candidate.size}  "
            f"修改时间 {datetime.fromtimestamp(candidate.mtime):%Y-%m-%d %H:%M:%S}\n"
            f"        {candidate.path}"
        )
    else:
        print(f"  无效  {candidate.path}\n        原因：{candidate.error}")


# ---------------------------------------------------------------------------
# 备份、原子写入与失败回滚
# ---------------------------------------------------------------------------


def create_backup(path: Path, original_data: bytes) -> Path:
    """在目标存档旁创建带时间戳的安装前备份，并写入配套 SHA-256 文件。

    备份名不叫 Campaign.sav，避免被自动定位逻辑再次当作活动存档。若同一秒
    内重复运行，使用递增后缀防止覆盖旧备份。copy2 后重新读取备份校验，
    确保备份完整后才允许继续修改原文件。
    """
    backup_dir = path.parent / BACKUP_DIR_NAME
    backup_dir.mkdir(exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    backup = backup_dir / f"Campaign_{stamp}_pre-ace.sav"
    counter = 1
    while backup.exists():
        backup = backup_dir / f"Campaign_{stamp}_{counter}_pre-ace.sav"
        counter += 1
    shutil.copy2(path, backup)
    if _sha256(backup.read_bytes()) != _sha256(original_data):
        raise UnlockError("备份文件校验失败，未改动原存档")
    checksum_file = backup.with_name(backup.name + ".sha256.txt")
    checksum_file.write_text(
        f"{_sha256(original_data)}  {backup.name}\n", encoding="utf-8"
    )
    return backup


def write_verified(path: Path, data: bytes) -> None:
    """把 data 写入同目录临时文件，校验哈希后原子替换目标，再读回验证。

    流程：
      1. 在目标同目录写入隐藏临时文件，避免跨卷移动导致非原子；
      2. flush + fsync，确保数据已落到文件系统；
      3. 对临时文件做 SHA-256 比较；
      4. os.replace() 原子替换目标（Windows 上要求目标未被其他进程占用）；
      5. 重新读取并调用 inspect_save()，确认最终文件可解析且 CRC 有效。

    任一步失败都会由 finally 清理临时文件；是否恢复原文件由调用方
    install_with_rollback() 决定。
    """
    temp = path.with_name(f".{path.name}.ace-tmp-{uuid4().hex}")
    try:
        with open(temp, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        if _sha256(temp.read_bytes()) != _sha256(data):
            raise UnlockError("临时文件校验失败，原存档未被替换")
        os.replace(temp, path)
        if path.read_bytes() != data:
            raise UnlockError("写入后校验失败")
        inspect_save(path.read_bytes())
    finally:
        if temp.exists():
            temp.unlink()


def install_with_rollback(path: Path, original: bytes, modified: bytes) -> None:
    """写入修改版；若写入或写入后校验失败，尝试自动写回原字节。"""
    try:
        write_verified(path, modified)
    except Exception as exc:
        try:
            # 只有目标确实已被改写时才需要恢复，避免写入前就失败时做无用覆盖。
            if path.read_bytes() != original:
                write_verified(path, original)
        except Exception as restore_exc:
            raise UnlockError(
                "写入失败，且自动恢复也失败。请立即用同目录 backup_ace_auto 中的备份恢复。"
            ) from restore_exc
        raise UnlockError(f"写入失败，已自动恢复原存档：{exc}") from exc


# ---------------------------------------------------------------------------
# 命令行入口与分阶段主流程
# ---------------------------------------------------------------------------


def build_arg_parser() -> argparse.ArgumentParser:
    """构建命令行参数解析器，并给出常用调用示例。"""
    parser = argparse.ArgumentParser(
        description=(
            "自动检索 ACE COMBAT 8 的 Campaign.sav，备份并解锁 ACE 难度，"
            "然后重新计算和验证校验值。"
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "常用方式：\n"
            "  python Unlock-Ace.py --dry-run\n"
            "  python Unlock-Ace.py --confirm-cloud-disabled\n"
            "  python Unlock-Ace.py --save \"D:\\backup\\Campaign.sav\" --dry-run\n"
        ),
    )
    parser.add_argument(
        "--save",
        type=Path,
        metavar="FILE",
        help="显式指定 Campaign.sav；省略时自动查找默认保存位置",
    )
    parser.add_argument(
        "--search-root",
        type=Path,
        action="append",
        default=[],
        metavar="DIR",
        help="额外搜索根目录；可重复使用，默认位置找不到存档时生效",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="只检查并预览将做的修改，不创建备份也不写文件",
    )
    parser.add_argument(
        "--list",
        action="store_true",
        help="列出找到的候选文件并退出，不修改任何内容",
    )
    parser.add_argument(
        "--confirm-cloud-disabled",
        action="store_true",
        help="确认已退出 Steam 并临时关闭该游戏的 Steam 云同步",
    )
    parser.add_argument(
        "--allow-running",
        action="store_true",
        help="不推荐：跳过 Steam/游戏进程检查（仍有云同步覆盖风险）",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    """脚本主流程：定位 → 检查 → 在内存中准备修改 → 安装并验证。

    返回值 0 表示成功、已解锁无需修改或 dry-run 完成；1 表示任何失败。
    所有可能修改磁盘的分支都会先通过 --confirm-cloud-disabled 与进程检查，
    将“读取/预览”和“真正写入”严格分开。
    """
    args = build_arg_parser().parse_args(argv)
    print("ACE COMBAT 8 自动解锁脚本")
    print("=" * 52)

    # 阶段 1/4：找到并只读校验存档。choose_candidate 已经包含完整解析和 CRC。
    print("[1/4] 检索存档")
    try:
        save_path, inspected = choose_candidate(args.save, args.search_root)
    except (OSError, SaveFormatError) as exc:
        print(f"错误：{exc}", file=sys.stderr)
        return 1
    for candidate in inspected:
        print_candidate(candidate)
    if args.list:
        # --list 只展示候选，不进入后续读取/修改步骤。
        return 0
    print(f"使用存档：{save_path}")

    try:
        original = save_path.read_bytes()
        _layout, state = inspect_save(original)
        # 这里只构造在内存中的新文件，不做任何磁盘写入。
        build = build_unlocked(original)
    except (OSError, SaveFormatError, UnlockError) as exc:
        print(f"错误：{exc}", file=sys.stderr)
        return 1

    print()
    # 阶段 2/4：展示解析结果。CRC 和 state 来自刚才的只读检查。
    print("[2/4] 检查状态")
    print(f"  格式：GVAS / LiveCampaignSaveGame / 版本 {state.saved_version}")
    print(f"  {describe_state(state)}")
    print(f"  UnlockData 记录数：{state.rule_count}")
    print(f"  CRC-32 有效：0x{_layout.checksum_stored:08X}")
    print(f"  文件 SHA-256：{_sha256(original)}")

    # 已解锁：无论 Steam 是否运行都不需要写文件，因此在这里直接成功结束。
    if build.status == "unlocked":
        print()
        print("[3/4] 修改")
        print("  ACE 已经解锁，无需修改。")
        print("  已解锁的存档不会再次追加 NewAceDifficulty 通知标记。")
        print()
        print("[4/4] 结果")
        print("  未写入任何文件。")
        return 0

    print()
    # 阶段 3/4：列出内存中已经构造并验证过的改动；此时仍没有写盘。
    print("[3/4] 准备修改（在内存中构造完整文件）")
    for change in build.changes:
        print(f"  - {change}")
    print("  - 重新计算 PackedData 的 CRC-32")
    print("  其余任务记录、难度、资源、物品与在线档案不修改。")

    cloud_caches = _steam_cloud_cache_files()
    if cloud_caches:
        print()
        print("  提示：检测到 Steam 云缓存记录。修改前请临时关闭该游戏的 Steam 云。")
        print(f"        {cloud_caches[0]}")

    if args.dry_run:
        # dry-run 只读；即使没有确认关闭云或 Steam 正在运行也允许预览。
        print()
        print("[4/4] 结果")
        print("  --dry-run：未创建备份，未写入任何文件。")
        return 0

    if not args.confirm_cloud_disabled:
        print()
        print("错误：尚未确认云同步已处理，未写入任何文件。", file=sys.stderr)
        print(
            "请完全退出游戏和 Steam，在游戏属性的通用页临时关闭 Steam 云，"
            "然后加 --confirm-cloud-disabled 重新运行。",
            file=sys.stderr,
        )
        return 1

    # 进程检查：避免覆盖游戏正在使用的文件，或写入后被云同步/运行中进程回写。
    running = _relevant_running_processes()
    if running and not args.allow_running:
        print()
        print(
            "错误：检测到 Steam/游戏/反作弊进程仍在运行："
            + ", ".join(running),
            file=sys.stderr,
        )
        print("请完全退出它们后重试；未写入任何文件。", file=sys.stderr)
        return 1
    if running and args.allow_running:
        print("  警告：--allow-running 已指定，忽略正在运行的进程：")
        print("        " + ", ".join(running))

    try:
        # 真正的写入从这里开始：先备份并校验，再替换，最后再次读取验证。
        backup = create_backup(save_path, original)
        print(f"  安装前备份：{backup}")
        install_with_rollback(save_path, original, build.result_data)
        installed = save_path.read_bytes()
        _installed_layout, installed_state = inspect_save(installed)
        # write_verified 已校验过一次；这里再核对磁盘内容与内存结果完全相同，
        # 并确认重新解析后 ACE 确实处于解锁状态。
        if installed != build.result_data or not installed_state.ace_unlocked:
            raise UnlockError("最终验证失败，请用安装前备份恢复")
    except (OSError, SaveFormatError, UnlockError) as exc:
        print(f"错误：{exc}", file=sys.stderr)
        return 1

    print()
    # 阶段 4/4：向用户报告最终状态和后续 Steam 云操作顺序。
    print("[4/4] 结果")
    print("  ACE 解锁版已写入并通过结构、字段和 CRC-32 校验。")
    print(f"  修改后文件大小：{len(installed)} 字节")
    print(f"  修改后 SHA-256：{_sha256(installed)}")
    print(f"  {describe_state(installed_state)}")
    print()
    print("后续：保持 Steam 云关闭，正常通过 Steam 启动游戏并确认 ACE 可选。")
    print("      确认成功并正常退出游戏后，再重新开启该游戏的 Steam 云；")
    print("      若出现云冲突，选择本地（较新的修改版），不要下载远端旧档。")
    return 0


# 作为命令行脚本直接运行时才进入主流程；被其他 Python 代码导入时可复用
# 上述解析、检查函数而不产生副作用。
if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except KeyboardInterrupt:
        # Ctrl+C 属于用户主动取消：不当作配置错误，返回常见的 130。
        print("\n已取消。", file=sys.stderr)
        raise SystemExit(130)
