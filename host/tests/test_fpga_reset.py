"""Programming must initialize the harness before releasing the chip."""
import asyncio
from unittest.mock import AsyncMock

import pytest

from lilikoi.daemon import Board
from lilikoi.errors import LilikoiError
from lilikoi.settings import Settings


@pytest.mark.parametrize('failure', [None, 'program', 'done', 'reset'])
def test_program_initializes_harness_or_propagates_failure(tmp_path, monkeypatch, failure):
    bitstream = tmp_path / 'test.bit'
    bitstream.write_bytes(b'bitstream')
    cfg = tmp_path / 'test.cfg'
    cfg.write_text('')
    settings = Settings(openocd_cfg=str(cfg), fpga_done_timeout=0)
    board = Board('test', tmp_path)
    events = []

    async def program(*args):
        events.append('program')
        if failure == 'program':
            raise LilikoiError('OPENOCD_FAILED', 'program failed')

    async def mcu(settings, *args, **kwargs):
        events.append(args)
        if args == ('fpga', 'done'):
            return {'done': '0' if failure == 'done' else '1'}
        if args == ('reset', 'fpga', 'pulse', 50) and failure == 'reset':
            raise LilikoiError('MCU_TIMEOUT', 'reset failed')
        return {}

    monkeypatch.setattr('lilikoi.daemon.openocd.program', program)
    monkeypatch.setattr(board, 'mcu', mcu)
    monkeypatch.setattr(board, '_stop_run', AsyncMock())
    if failure:
        with pytest.raises(LilikoiError) as exc:
            asyncio.run(board.program_fpga(settings, {'bitstream': str(bitstream)}))
        assert exc.value.code == {'program': 'OPENOCD_FAILED', 'done': 'FPGA_NOT_DONE', 'reset': 'MCU_TIMEOUT'}[failure]
        assert ('reset', 'chip', 'release') not in events
        if failure in ('program', 'done'):
            assert ('reset', 'fpga', 'pulse', 50) not in events
    else:
        assert asyncio.run(board.program_fpga(settings, {'bitstream': str(bitstream)})) == {'done': '1'}
        assert events == ['program', ('fpga', 'done'), ('reset', 'fpga', 'pulse', 50), ('reset', 'chip', 'release')]
