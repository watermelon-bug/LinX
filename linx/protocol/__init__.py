"""IPMSG / 飞秋协议层。

四个模块各司其职，互不依赖：

  * :mod:`constants`  —— 命令字、选项位、文件属性、状态表、路径常量
  * :mod:`packet`     —— 报文头的编解码（``Ver:PacketNo:Name:Host:Cmd:Extra``）
  * :mod:`attachment` —— 附件条目与附件清单的编解码
  * :mod:`richtext`   —— 正文里的私有富文本标记 ``{/font;...;}``

这一层是**纯函数式**的：不碰网络、不碰磁盘（``describe_local_path`` 除外，
它只是 ``os.stat`` 的薄封装），因此可以在没有 UI、没有网卡的环境下完整单测。
"""

from .attachment import (
    Attachment,
    decode_attachments,
    describe_local_path,
    encode_attachments,
    walk_directory,
)
from .constants import (
    ABSENCE_STATES,
    DEFAULT_ENCODING,
    DEFAULT_PORT,
    FEIQ_VER_TAG,
    LEGACY_ENCODING,
    MAX_PACKET_BYTES,
    PROTOCOL_VERSION,
    TRANSFER_CHUNK_BYTES,
    UTF8_OPTIONS,
    Command,
    FileAttr,
    FileType,
    Option,
    command_name,
    decode_command,
    encode_command,
    feiq_version_string,
    has_option,
    parse_feiq_version,
)
from .packet import Packet, build, next_packet_no, sniff_encoding
from .richtext import (
    FontSpec,
    Marker,
    Run,
    decode_body,
    find_markers,
    first_font,
    has_markup,
    parse_payload,
    split_runs,
    strip_markup,
)

__all__ = [
    # constants
    "ABSENCE_STATES",
    "DEFAULT_ENCODING",
    "DEFAULT_PORT",
    "FEIQ_VER_TAG",
    "LEGACY_ENCODING",
    "MAX_PACKET_BYTES",
    "PROTOCOL_VERSION",
    "TRANSFER_CHUNK_BYTES",
    "UTF8_OPTIONS",
    "Command",
    "FileAttr",
    "FileType",
    "Option",
    "command_name",
    "decode_command",
    "encode_command",
    "feiq_version_string",
    "has_option",
    "parse_feiq_version",
    # packet
    "Packet",
    "build",
    "next_packet_no",
    "sniff_encoding",
    # attachment
    "Attachment",
    "decode_attachments",
    "describe_local_path",
    "encode_attachments",
    "walk_directory",
    # richtext
    "FontSpec",
    "Marker",
    "Run",
    "decode_body",
    "find_markers",
    "first_font",
    "has_markup",
    "parse_payload",
    "split_runs",
    "strip_markup",
]
