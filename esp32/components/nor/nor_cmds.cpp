#include "cfg_bus.hpp"
#include "host_link.hpp"
#include "nor.hpp"

namespace Nor {
namespace {
using HostLink::Args;
using HostLink::Error;
using HostLink::Reply;

void InfoCmd(Args &, Reply &reply)
{
    uint8_t id[3] = {};
    reply.PutU8(ReadId(id));
    reply.Put(id, 3);
}

void ReadCmd(Args &args, Reply &reply)
{
    const uint32_t addr = args.U32();
    const uint16_t len = args.U16();
    if (args.Bad() || len > 4096) {
        reply.Fail(Error::BadArgs);
        return;
    }
    uint8_t *buf = HostLink::Scratch();
    if (Read(addr, buf, len)) {
        reply.Put(buf, len);
    }
    else {
        reply.Fail(Error::Failed, "read failed");
    }
}

void EraseCmd(Args &args, Reply &reply)
{
    const uint32_t addr = args.U32();
    const uint32_t len = args.U32();
    if (args.Bad() || ((addr | len) & 0xFFF)) {
        reply.Fail(Error::BadArgs, "4 KB multiples");
        return;
    }
    if (!Erase(addr, len)) {
        reply.Fail(Error::Failed, "erase failed (protected?)");
    }
}

void WriteCmd(Args &args, Reply &reply)
{
    const uint32_t addr = args.U32();
    const size_t len = args.Remaining();
    const uint8_t *data = args.Bytes(len);
    if (args.Bad() || len > 4096) {
        reply.Fail(Error::BadArgs);
        return;
    }
    if (!Write(addr, data, len)) {
        reply.Fail(Error::Failed, "program failed (protected?)");
    }
}

void CrcCmd(Args &args, Reply &reply)
{
    const uint32_t addr = args.U32();
    const uint32_t len = args.U32();
    uint32_t crc;
    if (args.Bad()) {
        reply.Fail(Error::BadArgs);
        return;
    }
    if (Crc32(addr, len, &crc)) {
        reply.PutU32(crc);
    }
    else {
        reply.Fail(Error::Failed, "CRC failed");
    }
}

// The same with the FPGA held in reset (oxctl fpga read/write): the whole flash,
// bitstream area included
bool NeedHeld(Reply &reply)
{
    if (!CfgBus::Held()) {
        reply.Fail(Error::Failed, "FPGA not held (fpga hold first)");
        return false;
    }
    return true;
}

void HeldIdCmd(Args &, Reply &reply)
{
    uint8_t id[3];
    if (NeedHeld(reply)) {
        if (ReadId(id)) {
            reply.Put(id, 3);
        }
        else {
            reply.Fail(Error::Failed, "SPI error");
        }
    }
}

void HeldReadCmd(Args &args, Reply &reply)
{
    if (NeedHeld(reply)) {
        ReadCmd(args, reply);
    }
}

void HeldEraseCmd(Args &args, Reply &reply)
{
    if (NeedHeld(reply)) {
        EraseCmd(args, reply);
    }
}

void HeldWriteCmd(Args &args, Reply &reply)
{
    if (NeedHeld(reply)) {
        WriteCmd(args, reply);
    }
}

void HeldCrcCmd(Args &args, Reply &reply)
{
    if (NeedHeld(reply)) {
        CrcCmd(args, reply);
    }
}

}

void RegisterCommands()
{
    HostLink::Register(HostLink::Cmd::NorInfo, InfoCmd);
    HostLink::Register(HostLink::Cmd::NorRead, ReadCmd);
    HostLink::Register(HostLink::Cmd::NorErase, EraseCmd);
    HostLink::Register(HostLink::Cmd::NorWrite, WriteCmd);
    HostLink::Register(HostLink::Cmd::NorCrc, CrcCmd);
    HostLink::Register(HostLink::Cmd::FlashId, HeldIdCmd);
    HostLink::Register(HostLink::Cmd::FlashRead, HeldReadCmd);
    HostLink::Register(HostLink::Cmd::FlashErase, HeldEraseCmd);
    HostLink::Register(HostLink::Cmd::FlashWrite, HeldWriteCmd);
    HostLink::Register(HostLink::Cmd::FlashCrc, HeldCrcCmd);
}

}
