"""轻量经验选策器。只采纳实际送达且当前可用的工具建议，回退顺序来自组件登记。"""

class Selector:
    version = "t144-experience-r2.1"

    def __init__(self, options, symbols):
        self.symbols=list(symbols)
        order=options["fallbackSymbols"]
        if not isinstance(order,list) or not order or len(set(order))!=len(order) or set(order)-set(symbols):
            raise ValueError("回退顺序必须使用已登记工具")
        self.order=tuple(order)

    def choose(self, observation):
        legal=observation["legalActions"]
        advice=observation.get("experienceContext")
        if advice and advice.get("reason")=="hit" and advice.get("id") and advice["payload"].get("tool") in legal:
            return advice["payload"]["tool"],{"policyVersion":self.version,"usedKnowledge":[advice["id"]]}
        choice=next((s for s in self.order if s in legal),legal[0])
        return choice,{"policyVersion":self.version,"usedKnowledge":[]}


def build_model(*,checkpoint,tokenizer,device,config):
    return Selector(config["options"],config["symbols"])
