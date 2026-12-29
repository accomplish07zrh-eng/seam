"""Desktop budgets. Reservations are synchronous on the broker event loop."""
FIELDS = ("calls", "batch", "tokens", "amount")


def limits(raw, prefs):
    if not isinstance(raw, dict) or set(raw) - set(FIELDS):
        raise ValueError("请检查任务预算")
    if any(type(v) is not int or not 0 <= v <= 10**12 for v in raw.values()):
        raise ValueError("预算需为非负整数")
    result = {k: v for k, v in raw.items() if v}
    if result.get("amount"):
        if not prefs["perInput"] or not prefs["perOutput"]:
            raise ValueError("请先在值守设置填写输入和输出单价")
        result.update(perInput=prefs["perInput"], perOutput=prefs["perOutput"])
    return result


class Meter:
    """Count attempts even on failure. Persist before forwarding, including review traffic."""
    def __init__(self, studio, task):
        self.studio = studio
        self.plan = task["plan"]
        self.limit = self.plan["budget"]
        ledger = studio.options.setdefault("metered", {})
        self.lane = ledger.setdefault(task["id"], dict(calls=0, tokens=0, amount=0))
        self.group = ledger.setdefault("batch-" + self.plan.get("batch", task["id"]), dict(batch=0))

    def counters(self):
        for key in FIELDS:
            if key in self.limit:
                row = self.group if key == "batch" else self.lane
                unit = 10**6 if key == "amount" else 1
                yield key, row, self.limit[key] * unit + row.get(key + "Extra", 0)

    def blocked(self):
        if self.studio.readonly or self.studio.warning:
            return "用量无法保存"
        for key, row, cap in self.counters():
            if row[key] >= cap:
                return key
        return ""

    def describe(self):
        names = dict(calls="本路请求", batch="整批请求", tokens="累计 Token", amount="估算费用")
        items = []
        for k, row, cap in self.counters():
            used = row[k]
            if k == "amount":
                used, cap = round(used/1e6, 4), cap//1000000
            items.append(f"{names[k]} {used}/{cap}")
        return " · ".join(items)

    def reserve(self):
        reason = self.blocked()
        if reason:
            return "预算已满，未发送新请求" if reason in FIELDS else reason
        self.lane["calls"] += 1
        self.group["batch"] += 1
        self.studio.save()
        return "用量无法保存，未发送新请求" if self.studio.warning else ""

    def record(self, inputs, outputs):
        self.lane["tokens"] += inputs + outputs
        self.lane["amount"] += inputs*self.limit.get("perInput", 0) + outputs*self.limit.get("perOutput", 0)
        self.studio.save()

    def extend(self, key):
        if key not in FIELDS or self.blocked() != key:
            raise ValueError("预算已变化，请刷新")
        for k, row, cap in self.counters():
            if k == key:
                extra = key + "Extra"
                old = row.get(extra, 0)
                row[extra] = old + self.limit[key] * (1000000 if key == "amount" else 1)
                self.studio.save()
                if self.studio.warning:
                    row[extra] = old
                    raise ValueError("未保存追加预算")
                return
