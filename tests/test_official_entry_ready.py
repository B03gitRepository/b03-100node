"""普通用户 Compose 中两个角色启动先后不确定。只有正确的 OM 已就绪才允许 RC 开局。"""
import json
from pathlib import Path
import sys
import unittest
from io import BytesIO
from unittest.mock import patch
from urllib.error import HTTPError, URLError

ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT/"src"))
from official_entry import rc_command, wait_for_om


class OmReadinessTest(unittest.TestCase):
    url="http://ops-agent:10830/"

    def card(self,role="agent_om"):
        return BytesIO(json.dumps({"name":"B03 packet "+role,"version":"1","skills":[{"id":"b03.packet."+role}],
             "supportedInterfaces":[{"url":self.url,"protocolBinding":"JSONRPC","protocolVersion":"1.0"}]}).encode())

    def test_waits_for_registered_om_after_connection_refusal(self):
        with patch("urllib.request.build_opener") as factory, patch("time.sleep"):
            opener=factory.return_value
            opener.open.side_effect=[URLError("not ready"),self.card()]
            wait_for_om(self.url)
        self.assertEqual(opener.open.call_count,2)
        self.assertEqual(opener.open.call_args.args[0],self.url+".well-known/agent-card.json")

    def test_compose_switches_reach_same_official_cli(self):
        env = {"B03_RUN_ID":"smoke", "B03_OPEN_TOKEN":"unit", "B03_MODEL_API_KEY":"unit",
               "B03_OM_URL":self.url, "B03_OPEN_BASE_URL":"http://localhost:10100",
               "B03_SUITE_ID":"test", "B03_SCENARIO_ID":"test", "B03_SCRIPT_ID":"1", "B03_END_SECONDS":"60"}
        with patch.dict("os.environ",env,clear=True):
            args,_=rc_command()
            self.assertNotIn("--official-dynamic-tools",args)
            self.assertNotIn("--official-continue-after-readback",args)
        with patch.dict("os.environ",{**env,"B03_DYNAMIC_TOOLS":"1","B03_CONTINUE_AFTER_READBACK":"1"},clear=True):
            args,_=rc_command()
            self.assertEqual(args.count("--official-dynamic-tools"),1)
            self.assertEqual(args.count("--official-continue-after-readback"),1)
            self.assertEqual(args[args.index("--policy")+1],"model")
        with patch.dict("os.environ",{**env,"B03_DYNAMIC_TOOLS":"auto"},clear=True):
            with self.assertRaisesRegex(ValueError,"0 或 1"):rc_command()

    def test_wrong_role_bad_interface_and_redirect_stop_before_start(self):
        with patch("urllib.request.build_opener") as factory:
            opener=factory.return_value
            opener.open.return_value=self.card("agent_rc")
            with self.assertRaises(ValueError):
                wait_for_om(self.url)
            changed=json.loads(self.card().read())
            changed["supportedInterfaces"][0]["url"]="http://other:10830/"
            opener.open.return_value=BytesIO(json.dumps(changed).encode())
            with self.assertRaises(ValueError):
                wait_for_om(self.url)
            opener.open.side_effect=HTTPError(self.url,302,"redirect",None,None)
            with self.assertRaises(ValueError):
                wait_for_om(self.url)

    def test_timeout_happens_without_creating_official_work(self):
        with patch("urllib.request.build_opener") as factory, patch("time.monotonic",side_effect=[0,0,.1,2,2]):
            factory.return_value.open.side_effect=URLError("not ready")
            with self.assertRaises(TimeoutError):
                wait_for_om(self.url,timeout=1)
