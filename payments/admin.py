from django.contrib import admin

from . import models as m

for model in (m.Member, m.CostCentre, m.BudgetLine, m.MonthlyBudget, m.Person, m.ApprovalRule, m.PaymentRequest,
              m.Decision, m.PaymentBatch, m.Payment, m.Settlement, m.QuickBooksExport, m.OutboundEmail):
    admin.site.register(model)


@admin.register(m.AuditLog)
class AuditAdmin(admin.ModelAdmin):
    list_display = ("at", "actor", "action", "request", "message")

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False
