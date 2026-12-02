"""在受控时钟下验证同批较慢的记录不会饿死排在后的收回。"""
import contextlib
from pathlib import Path
import sys
import tempfile
import unittest
from unittest import mock

sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "node"))
import agent


class StopLoop(Exception):
    pass


class NodeQueueTest(unittest.TestCase):
    def test_slow_batch_keeps_issued_time_and_prioritizes_revocation(self):
        with tempfile.TemporaryDirectory() as root:
            cfg = {"directory": root, "port_min": 22000, "port_max": 22050, "bind": "127.0.0.1",
                   "edge_port": 0, "local_children": True, "token": "queue-test-node"}
            tick = [1000]
            seq = tick[0] * 10**9
            def decision(n, state):
                return dict(ID=f"RG-{n:04d}", State=state, Key="x"*40 if state=="active" else "",
                            Rev=2, Version=1, End=1000, Verified=1000, Port=22000+n, Artifact=None)
            sample = {"Sequence": seq, "Decisions": [decision(1,"active"), decision(2,"revoked"), decision(3,"revoked")]}
            results = []
            def exchange(_cfg, reports=None):
                if reports is None:
                    return sample
                results.extend(reports)
                raise StopLoop()
            def slow_stop(_self, _id):
                tick[0] += 35
            with contextlib.ExitStack() as stack:
                stack.enter_context(mock.patch.object(agent, "boot_id", return_value="queue-fixture"))
                stack.enter_context(mock.patch.object(agent, "boot_seconds", lambda: float(tick[0])))
                stack.enter_context(mock.patch.object(agent,"exchange",exchange))
                stack.enter_context(mock.patch.object(agent.time,"time",lambda: tick[0]))
                stack.enter_context(mock.patch.object(agent.Supervisor,"stop",slow_stop))
                stack.enter_context(mock.patch.object(agent.signal,"signal"))
                stack.enter_context(mock.patch.object(agent.http.server,"ThreadingHTTPServer"))
                with self.assertRaises(StopLoop):
                    agent.run(cfg,"unused")
            self.assertEqual([r["ID"] for r in results], ["RG-0002","RG-0003","RG-0001"])
            self.assertTrue(all(not r["Failed"] and r["OldExited"] for r in results))
            self.assertEqual(agent.current(cfg,"RG-0003")["verified"],1000)


if __name__=="__main__":
    unittest.main()
