from . import services as svc
from .models import PaymentRequest, Role


def nav(request):
    u = request.user
    if not u.is_authenticated:
        return {}
    pending = [r for r in PaymentRequest.objects.filter(status=PaymentRequest.Status.WITH_APPROVER)
               .select_related("line__cost_centre", "payee__user") if svc.can_act(u, r)]
    return {"approve_count": len(pending), "is_finance": svc.is_finance(u), "sees_all": svc.sees_everything(u),
            "is_head": svc.has_role(u, Role.HEAD), "inbox_count": u.inbox.count()}
