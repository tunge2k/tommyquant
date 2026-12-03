"""
掘金量化 gRPC 协议消息类 (运行时动态构建, 不依赖 gm SDK)

背景
----
掘金官方 SDK (gm) 只发布旧式预生成的 `_pb2.py`:
    from google.protobuf import descriptor as _descriptor
    _descriptor.FileDescriptor(...)          # protobuf 3.x 构造式
在 protobuf 4+ (容器内 7.x) 下会直接报
    "Descriptors cannot not be created directly"
且 wheel 内**不含 .proto 源文件**, 无法用 grpcio-tools 重新生成。

方案
----
把各 .proto 的 FileDescriptorProto 原始字节 (serialized_pb) 内嵌到
`descriptors.py`, 运行时用 DescriptorPool 动态注册并构造消息类。
该方式与 protobuf 版本解耦, 3.20.3 (本地) 与 7.x (容器) 通用。

用到的 proto:
    gm/pb/tradetime.proto    data.api
    gm/pb/common.proto       core.api
    gm/pb/history.proto      history.api
    gm/pb/data.proto         data.api
    gm/pb/fundamental.proto  fundamental.api
"""
import base64

from google.protobuf import descriptor_pool, descriptor_pb2, message_factory

from .descriptors import DESCRIPTOR_BYTES

__all__ = [
    "get_pool",
    "get_class",
    "GetHistoryBarsReq", "GetHistoryBarsNReq", "GetCurrentTicksReq",
    "Bar", "Bars",
    "Dividend", "Dividends",
    "GetDividendsReq",
    "GetDividendsSnapshotReq",
    "GetInstrumentsReq", "Instrument", "Instruments",
    "GetTradingDatesReq", "GetTradingDatesRsp",
    "GetPreviousTradingDateReq", "GetPreviousTradingDateRsp",
    "GetNextTradingDateReq", "GetNextTradingDateRsp",
]

# 依赖顺序: 被依赖者在前
_ORDER = [
    "gm/pb/tradetime.proto",
    "gm/pb/common.proto",
    "gm/pb/history.proto",
    "gm/pb/data.proto",
    "gm/pb/fundamental.proto",
]

_POOL = None


def get_pool() -> descriptor_pool.DescriptorPool:
    """构建并缓存 DescriptorPool (含全部掘金 proto + timestamp 依赖)"""
    global _POOL
    if _POOL is not None:
        return _POOL

    pool = descriptor_pool.DescriptorPool()

    # google/protobuf/timestamp.proto 是外部依赖, 手动注册
    from google.protobuf import timestamp_pb2
    ts = descriptor_pb2.FileDescriptorProto()
    ts.ParseFromString(timestamp_pb2.DESCRIPTOR.serialized_pb)
    pool.Add(ts)

    for fname in _ORDER:
        raw = DESCRIPTOR_BYTES.get(fname)
        if raw is None:
            raise RuntimeError("缺少掘金 proto 描述符: %s" % fname)
        fdp = descriptor_pb2.FileDescriptorProto()
        fdp.ParseFromString(base64.b64decode(raw))
        pool.Add(fdp)

    _POOL = pool
    return pool


def get_class(full_name: str):
    """按全限定名取消息类, 如 'history.api.GetHistoryBarsReq'"""
    pool = get_pool()
    desc = pool.FindMessageTypeByName(full_name)
    # protobuf >= 4.22 用 GetMessageClass; 3.x 用 MessageFactory.GetPrototype
    getter = getattr(message_factory, "GetMessageClass", None)
    if getter is not None:
        return getter(desc)
    return message_factory.MessageFactory(pool).GetPrototype(desc)


def _export():
    """把常用消息类挂到模块命名空间"""
    g = globals()
    for name in (
        # history.api
        "GetHistoryBarsReq", "GetHistoryBarsNReq", "GetCurrentTicksReq",
        # data.api
        "Bar", "Bars", "Dividend", "Dividends", "Instrument", "Instruments",
        # fundamental.api
        "GetDividendsReq", "GetDividendsSnapshotReq", "GetInstrumentsReq",
        "GetTradingDatesReq", "GetTradingDatesRsp",
        "GetPreviousTradingDateReq", "GetPreviousTradingDateRsp",
        "GetNextTradingDateReq", "GetNextTradingDateRsp",
    ):
        pkg = _PKG_OF[name]
        g[name] = get_class("%s.%s" % (pkg, name))


# 消息名 -> proto 包名
_PKG_OF = {
    "GetHistoryBarsReq": "history.api",
    "GetHistoryBarsNReq": "history.api",
    "GetCurrentTicksReq": "history.api",
    "Bar": "data.api",
    "Bars": "data.api",
    "Dividend": "data.api",
    "Dividends": "data.api",
    "Instrument": "data.api",
    "Instruments": "data.api",
    "GetDividendsReq": "fundamental.api",
    "GetDividendsSnapshotReq": "fundamental.api",
    "GetInstrumentsReq": "fundamental.api",
    "GetTradingDatesReq": "fundamental.api",
    "GetTradingDatesRsp": "fundamental.api",
    "GetPreviousTradingDateReq": "fundamental.api",
    "GetPreviousTradingDateRsp": "fundamental.api",
    "GetNextTradingDateReq": "fundamental.api",
    "GetNextTradingDateRsp": "fundamental.api",
}

_export()
