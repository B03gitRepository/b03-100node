"""把工单上显式投递的有界预算交给既有 X 求解程序。"""
from collab_patch_rule import Router
from knowledge.rule_experience import ROW, VALUES


class ExperienceBudgetRouter(Router):
    def solve_action(self, request):
        hints=[r for r in request.get("knowledgeContext",[]) if r.get("schema")==ROW]
        if len(hints)>1:
            raise ValueError("同张工单收到多个预算参数")
        mode="shared"
        ids=[]
        if hints:
            row=hints[0]
            if row["targetTool"]!=request["action"]["id"] or set(row["parameters"])!={"perTierSearchBudget"}:
                raise ValueError("预算参数与授权工具不符")
            mode=row["parameters"]["perTierSearchBudget"]
            if mode not in VALUES:
                raise ValueError("搜索预算参数超出约定")
            ids=[row["id"]]
        reply=Router(mode).solve_action(request)
        reply["audit"]["usedKnowledge"].extend(ids)
        reply["audit"]["ruleExperienceUsed"]=ids
        return reply


def build_rules(*,config):
    return ExperienceBudgetRouter()
