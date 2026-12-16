import json
import struct

import pytest
from click.testing import CliRunner

from modbus_cli import cli as cli_module
from modbus_cli import mbmap


def reg(**kw):
    base = dict(name="r", area="holding", address=0, type="uint16")
    base.update(kw)
    return mbmap.Register(**base)


def words(fmt, value):
    data = struct.pack(">" + fmt, value)
    return [struct.unpack(">H", data[i:i + 2])[0] for i in range(0, len(data), 2)]


def test_integers_and_signs():
    assert mbmap.decode(reg(type="uint16"), [65535]) == 65535
    assert mbmap.decode(reg(type="int16"), [65535]) == -1
    assert mbmap.decode(reg(type="int32"), words("i", -70000)) == -70000
    assert mbmap.decode(reg(type="uint64"), words("Q", 2 ** 63 + 5)) == 2 ** 63 + 5


@pytest.mark.parametrize("byte_little,word_little", [(False, False), (False, True), (True, False), (True, True)])
def test_float_orders(byte_little, word_little):
    w = words("f", 12.5)  # [AB, CD] on a big/big wire
    if word_little:
        w = list(reversed(w))
    if byte_little:
        w = [((x & 0xFF) << 8) | (x >> 8) for x in w]
    r = reg(type="float32", byte_little=byte_little, word_little=word_little)
    assert mbmap.decode(r, w) == 12.5


def test_scale_offset_and_exponent():
    assert mbmap.decode(reg(type="int16", scale=0.1), [235]) == 23.5
    assert mbmap.decode(reg(type="uint16", scale=2, offset=-40), [100]) == 160
    assert mbmap.decode(reg(type="uint16", scale_factor="Exp"), [123], exponent=-2) == 1.23


def test_bits_enum_and_bool():
    flags = reg(type="bool", bit=3)
    assert mbmap.decode(flags, [0b1000]) is True
    assert mbmap.decode(flags, [0b0111]) is False
    field = reg(type="uint16", bit=4, bits=4, enum={2: "Starting"})
    assert mbmap.decode(field, [0x0020]) == "Starting"
    assert mbmap.decode(field, [0x0030]) == 3
    assert mbmap.decode(reg(area="coil", type="bool"), True) is True


def test_string_trims_padding():
    r = reg(type="string", length=4)
    assert mbmap.decode(r, [0x4142, 0x4300, 0, 0]) == "ABC"
    little = reg(type="string", length=1, byte_little=True)
    assert mbmap.decode(little, [0x4241]) == "AB"


DOC = {
    "mbmap": 2, "vendor": "Acme", "model": "M1", "unit_id": "0x05", "address_base": 1,
    "word_order": "little",
    "enums": {"state": {"0": "Off", "1": "On"}},
    "registers": [
        {"name": "Energy", "area": "input", "address": 1, "type": "uint32", "scale": 0.01, "unit": "kWh"},
        {"name": "State", "area": "holding", "address": 3, "type": "uint16", "enum": "state"},
        {"name": "Tag", "area": "holding", "address": "0x0A", "type": "string", "length": 2,
         "word_order": "big", "group": "Info"},
    ],
}


def test_parse_applies_file_defaults():
    mf = mbmap.parse(DOC)
    assert (mf.vendor, mf.model, mf.unit_id) == ("Acme", "M1", 5)
    energy, state, tag = mf.registers
    assert (energy.address, energy.word_little, energy.count) == (0, True, 2)
    assert state.enum == {0: "Off", 1: "On"}
    assert (tag.address, tag.word_little, tag.group) == (9, False, "Info")


@pytest.mark.parametrize("doc", [
    {"mbmap": 1, "registers": []},
    {"registers": []},
    {"mbmap": 2},
    {"mbmap": 2, "registers": [{"name": "x", "area": "nope", "address": 0, "type": "uint16"}]},
    {"mbmap": 2, "registers": [{"name": "x", "area": "holding", "address": 0, "type": "uint16", "enum": "missing"}]},
    {"mbmap": 2, "registers": [{"name": "x", "area": "holding", "address": -1, "type": "uint16"}]},
])
def test_parse_refuses_bad_files(doc):
    with pytest.raises(mbmap.MbmapError):
        mbmap.parse(doc)


class FakeResponse:
    def __init__(self, registers=None, bits=None):
        self.registers = registers
        self.bits = bits

    def isError(self):
        return False


class FakeClient:
    def __init__(self):
        self.requests = []

    def close(self):
        pass


def test_map_command_reads_decodes_and_reports_errors(tmp_path, monkeypatch):
    path = tmp_path / "m1.mbmap.json"
    path.write_text(json.dumps(DOC))
    # Energy: word little, so [low, high] = [0x86A0, 0x0001] = 100000 (x 0.01 kWh)
    memory = {("input", 0): [0x86A0, 0x0001], ("holding", 2): [1]}

    monkeypatch.setattr(cli_module, "_make_client", lambda *a, **k: FakeClient())

    def fake_read(client, area, address, count, slave, silent=False):
        client.requests.append((area, address, count, slave))
        if (area, address) in memory:
            return FakeResponse(registers=memory[(area, address)])
        return None

    monkeypatch.setattr(cli_module, "_read_registers", fake_read)

    result = CliRunner().invoke(cli_module.cli, ["map", "host", str(path), "--json"])
    assert result.exit_code == 2  # the string register is not in the fake memory
    out = json.loads(result.output)
    by_name = {r["name"]: r for r in out["registers"]}
    assert out["slave"] == 5
    assert by_name["Energy"]["value"] == 1000.0
    assert by_name["State"]["value"] == "On"
    assert by_name["Tag"]["error"] == "Modbus error"

    only_info = CliRunner().invoke(cli_module.cli, ["map", "host", str(path), "--json", "-g", "Info", "-u", "9"])
    assert [r["name"] for r in json.loads(only_info.output)["registers"]] == ["Tag"]
    assert json.loads(only_info.output)["slave"] == 9


def test_map_command_refuses_other_files(tmp_path):
    path = tmp_path / "x.json"
    path.write_text('{"mbmap": 1, "registers": []}')
    result = CliRunner().invoke(cli_module.cli, ["map", "host", str(path)])
    assert result.exit_code == 1
