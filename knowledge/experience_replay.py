"""基于已保存工单与原工具实现指纹，离线复算特征提取、经验检索与实际选策。"""
import hashlib

from knowledge.agent_facts import evidence_digest, order_records
from knowledge.experience import extract
from knowledge.experience_binding import ExperiencePort, require_replayable_catalog
from knowledge.experience_edition import canonical
from knowledge import experience_flow as flow


def archived_port(conditions):
    components = conditions.get("components") or {}
    binding = components.get("knowledge",{}).get("experienceBinding")
    proof = conditions.get("provenance") or {}
    archived = proof.get("experience")
    if binding is None:
        if archived is not None:
            raise ValueError("回执出现未登记的经验资产")
        return None
    if not isinstance(archived,dict) or set(archived)!={"sha256","text"} or not isinstance(archived["text"],str):
        raise ValueError("缺少已登记的原始经验资产")
    pin = binding["sha256"]
    tree = proof["providers"]["knowledge"]["assets"].get(binding["asset"])
    if tree!={"type":"file","sha256":pin} or archived["sha256"]!=pin:
        raise ValueError("组件、提供方和经验原件校验值不一致")
    files = conditions["implementationSha256"]
    names = {"src/rule_component.py","src/rule_patch.py","knowledge/formulas-v1.json"}
    if not names.issubset(files):
        raise ValueError("回执缺少被比较规则的实现来源")
    pins = {k:v for k,v in files.items() if k in names or k.startswith("src/rules/") and k.endswith(".py")}
    catalog=components["catalog"]
    structure={"catalog":catalog,"rules":components["rules"],"files":pins}
    from knowledge.experience_rule_source import BINDING_V2, archived_rule_source
    semantics = (archived_rule_source(components, proof, files) if binding.get("schema") == BINDING_V2
                 else hashlib.sha256(canonical(structure)).hexdigest())
    import json
    from knowledge.rule_experience import MATCHING as BUDGET, provider_modules, accepts
    providers=None
    if json.loads(archived["text"]).get("matching")==BUDGET:
        if not accepts(components["rules"]):
            raise ValueError("归档的规则契约没有启用所登记的参数")
        declared=proof["providers"]["rules"]["localModules"]
        providers={name:files["src/"+name+".py"] for name in provider_modules(components["rules"])}
        if declared!={name:{"type":"file","sha256":sha} for name,sha in providers.items()}:
            raise ValueError("规则提供方来源与经验版不符")
    port=ExperiencePort.from_receipt(binding,archived["text"].encode("utf-8"),catalog["symbols"],semantics,catalog["version"],providers=providers)
    return port if port.enabled else None


def legal_from_order(conditions, state, diagnosis, plan, claimed):
    from rule_replay import replay_diagnosis
    roles,snapshot,config,_,rebuilt,policy_hash=replay_diagnosis(conditions,state)
    if (plan["policy_hash"]!=policy_hash or plan["authorized"]!=rebuilt["authority"]["executableServiceIds"]
            or any(diagnosis.get(k)!=v for k,v in rebuilt.items())):
        raise ValueError("经验查询的写权限与原快照不符")
    native=roles.enumerate_actions(snapshot,rebuilt["authority"],config)
    offered=[action["id"] for action in native]
    rules=conditions["components"]["rules"]
    policy=conditions["rcPolicy"]
    if rules["entrypoint"]!="builtin":
        from rule_patch import catalog as patch_catalog
        opts=rules.get("options",{})
        require_replayable_catalog(rules)
        symbols=conditions["components"]["catalog"]["symbols"]
        all_rows=patch_catalog(opts.get("customTools",{}),{a["id"]:a for a in native if a["id"] in symbols},
                               snapshot,rebuilt["authority"])
        supplied=set(opts.get("providedNative",[]))|set(opts.get("customTools",{}))
        policy_symbols=policy.get("symbols",symbols)
        required=(set(all_rows)-supplied)&set(policy_symbols)
        if not required<=set(claimed)<=all_rows.keys():
            raise ValueError("登记规则可选范围或原生必备工具不符")
        offered=[s for s in symbols if s in claimed]
    mapping=policy.get("symbols",offered)
    expected=[s for s in mapping if s in offered]
    if claimed!=expected:
        raise ValueError("经验检索目录与此工单实际可选的工具不符")
    return expected


def verify(conditions, events):
    port=archived_port(conditions)
    plans=order_records(events,"b03_rc_plan")
    if port is None:
        if any("experience_work_order" in p or
               "experienceContext" in p.get("tool_choice",{}).get("observation",{}) for p in plans.values()):
            raise ValueError("经验端口已停用，工单中仍有经验记录")
        return None
    states=order_records(events,"b03_observation_evidence","plan")
    diagnoses=order_records(events,"b03_om_diagnosis")
    model=conditions["components"]["model"]
    receipts=[]
    first=True
    for work,plan in plans.items():
        row=plan.get("experience_work_order")
        diagnosis=diagnoses[work]
        due=bool(plan["real_solver_calls"])
        if due!=flow.decision_due(diagnosis) or (row is not None)!=due:
            raise ValueError("经验查询与原工单决策边界不符")
        if not due:
            continue
        fields={"schema","observation","scope","legalActions","result","modelDelivered","modelUsed","queryWallNs","consumerAuditWallNs"}
        if port.rule_parameters:fields.add("ruleDelivery")
        if not isinstance(row,dict) or set(row)!=fields or row["schema"]!=flow.WORK_ORDER:
            raise ValueError("工单经验回执格式错误")
        state=states[work]["state"]
        snap=evidence_digest(state)
        stamp=state["now_ns"]
        message=row["observation"]
        if any(r.get("snapshot_id")!=snap or r["time_ns"]!=stamp for r in (plan,states[work],diagnosis)):
            raise ValueError("经验回执中的时钟或源快照不相符")
        flow.check_envelope(message,port,work,snap,stamp)
        if message["features"]!=extract(state,diagnosis):
            raise ValueError("无法从原始已送达数据重建经验特征")
        scope="first-eligible-tool" if first else "reassessment"
        first=False
        legal=legal_from_order(conditions,state,diagnosis,plan,row["legalActions"])
        if row["scope"]!=scope or row["result"]!=port.query(message["features"],legal,scope):
            raise ValueError("经验编号、阶段、载荷或回退原因不可复算")
        choice=plan["tool_choice"]
        if choice["modelCalled"] and choice["observation"]["legalActions"]!=legal:
            raise ValueError("模型实际目录与经验检索目录不一致")
        delivered=bool(not port.rule_parameters and choice["modelCalled"] and flow.model_accepts(model,conditions["rcPolicy"]))
        if row["modelDelivered"] is not delivered or flow.check_model_use(row,choice,delivered)!=row["modelUsed"]:
            raise ValueError("选择器收到或采纳的经验与工单记录不符")
        if model["entrypoint"]=="experience_selector:build_model" and choice["modelCalled"]:
            from experience_selector import Selector
            reference=Selector(model["options"],model["symbols"])
            action,details=reference.choose(choice["observation"])
            if action!=choice["selected"] or details["usedKnowledge"]!=row["modelUsed"]:
                raise ValueError("已登记轻量选择器的实际动作无法独立复算")
        for field in ("queryWallNs","consumerAuditWallNs"):
            if type(row[field]) is not int or row[field]<0:
                raise ValueError("经验耗时非法")
        experience_ns=message["wallNs"]+row["queryWallNs"]+row["consumerAuditWallNs"]
        if port.rule_parameters:
            from knowledge.rule_experience import projection,check_consumption
            rule=row["ruleDelivery"];reg=conditions["components"]["rules"]
            if (not isinstance(rule,dict) or set(rule)!={"selected","row","prepareNs","auditNs","consumption"}
                    or rule["selected"]!=choice["selected"] or rule["row"]!=projection(row["result"],reg,choice["selected"])
                    or any(type(rule[v]) is not int or rule[v]<0 for v in ("prepareNs","auditNs"))
                    or rule["consumption"]!=check_consumption(rule,reg,plan["solver_audit"].get("rulePatch"),replay=True)):
                raise ValueError("无法从工单核实投递给规则的经验参数、采纳结果或耗时")
            experience_ns+=rule["prepareNs"]+rule["auditNs"]
        baseline=plan["solver_wall_ns"]+choice["selectionWallNs"]
        charge = plan.get("host_clock", {}).get("legacyRoleSubtotalNs", plan["decision_wall_ns"])
        if conditions["components"]["rules"]["entrypoint"]=="builtin":
            text_ns=sum(v["wallNs"] for v in plan.get("knowledge_contexts",{}).values())
            if charge!=baseline+text_ns+experience_ns:
                raise ValueError("经验开销未完整进入业务时钟")
        elif charge<baseline+experience_ns:
            raise ValueError("外部规则计时未完整覆盖经验处理和采纳核验")
        rule_proof={"ruleConsumption":row["ruleDelivery"]["consumption"]} if port.rule_parameters else {}
        receipts.append({**rule_proof,"work":work,"snapshot":snap,"scope":scope,"selected":choice["selected"],
                         "usedKnowledge":row["modelUsed"],"reason":row["result"]["reason"],
                         "knowledgeWallNs":experience_ns,"selectorWallNs":choice["selectionWallNs"]})
    return {"assetSha256":port.raw_sha256,"workOrders":receipts}
