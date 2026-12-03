"""真实角色代码的只读观测契约及双容器配置。"""
import os
from unittest.mock import Mock, patch
import unittest
from test_official_workorders import ok
from official_entry import rc_command
from official_role_transport import ObservationService, RemoteObservations, allowed_query


class ObservationTransportTests(unittest.TestCase):
    def test_catalog_is_read_only_and_restricted_to_operational_observations(self):
        for good in ("/events?sinceTsUs=1&limit=100","/services?page=1&size=50","/nodes/node_1",
                     "/topology","/time","/services/TSV1/path","/links/link-a"):
            self.assertTrue(allowed_query(good), good)
        for bad in ("/simulation/start","/evaluations","/services?x=1","//outside",
                    "/events?sinceTsUs=2&sinceTsUs=3","/services/../path","/services/TSV1/path?target=x"):
            self.assertFalse(allowed_query(bad), bad)

    def test_native_receipt_propagates_to_durable_recorder(self):
        row={"agent":"b03-om","resource":"/time","method":"GET","reply":ok(10, {"tsUs":10})}
        native=Mock(log=[row])
        om=ObservationService("http://localhost:10100","example",client=lambda *_:native)
        bus=Mock()
        def exchange(kind, work, snapshot, packet):
            result=om.handle({"kind":kind,"payload":packet})
            return result,{"task_id":work,"request_sha256":"req","artifact_sha256":"artifact","task_readback_matched":True}
        bus.exchange.side_effect=exchange;record=[]
        self.assertEqual(RemoteObservations(bus,record.append,"instance").get("/time"),row["reply"])
        native.get.assert_called_once_with("/time")
        self.assertEqual(record[0]["reply"],row["reply"])
        self.assertTrue(record[0]["omTransport"]["confirmed"])
        row["method"]="POST"
        with self.assertRaises(ValueError):
            RemoteObservations(bus,record.append,"instance").get("/time")

    def test_native_failure_keeps_original_attempts(self):
        native=Mock(log=[{"agent":"b03-om","resource":"/time","method":"GET","fault":"TimeoutError"}])
        native.get.side_effect=ConnectionError()
        om=ObservationService("http://localhost:10100","example",client=lambda *_:native)
        self.assertFalse(om.handle({"kind":"official_read","payload":{"resource":"/time"}})["received"])
        with self.assertRaises(ValueError):
            om.handle({"kind":"official_read","payload":{"resource":"/simulation/start"}})

    def test_rc_configuration_keeps_credentials_out_of_arguments_and_limits_initial_grant(self):
        env={"B03_RUN_ID":"dev1","B03_END_SECONDS":"30","B03_OPEN_TOKEN":"example-secret",
             "B03_POLICY":"I","B03_OM_URL":"http://ops-agent:10830/","B03_OPEN_BASE_URL":"http://host.containers.internal:10100",
             "B03_SUITE_ID":"example","B03_SCENARIO_ID":"example","B03_SCRIPT_ID":"01","B03_WRITABLE_SERVICES":"TSV1"}
        with patch.dict(os.environ,env,clear=True):
            cmd,directory=rc_command()
            self.assertNotIn("example-secret"," ".join(cmd))
            self.assertEqual(cmd[cmd.index("--services")+1],"TSV1")
            self.assertEqual(directory.name,"dev1")
            with patch.dict(os.environ,{"B03_WRITABLE_SERVICES":"all"}):
                with self.assertRaises(ValueError): rc_command()
