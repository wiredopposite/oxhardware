#include "cfg_bus.hpp"
#include "host_link.hpp"

namespace CfgBus {
namespace {
using HostLink::Args;
using HostLink::Error;
using HostLink::Reply;

void Info(Args &, Reply &reply)
{
    reply.PutU8(Cdone());
    reply.PutU8(Held());
}

void HoldCmd(Args &, Reply &reply)
{
    if (!Hold()) {
        reply.Fail(Error::Failed, "could not take the config bus");
    }
}

void ReleaseCmd(Args &args, Reply &reply)
{
    uint32_t timeout = args.Remaining() ? args.U32() : 1000;
    reply.PutU32(uint32_t(int32_t(Release(timeout))));
}

void ProbeCmd(Args &, Reply &reply)
{
    uint8_t id[3] = {};
    const uint8_t idle = Probe(id);
    if (idle == 0xFF) {
        reply.Fail(Error::Busy, "release the FPGA first");
        return;
    }
    reply.PutU8(idle);
    reply.Put(id, 3);
}

}

void RegisterCommands()
{
    HostLink::Register(HostLink::Cmd::FlashProbe, ProbeCmd);
    HostLink::Register(HostLink::Cmd::FpgaInfo, Info);
    HostLink::Register(HostLink::Cmd::FpgaHold, HoldCmd);
    HostLink::Register(HostLink::Cmd::FpgaRelease, ReleaseCmd);
}

}
