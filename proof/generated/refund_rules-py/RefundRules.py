import sys
from typing import Callable, Any, TypeVar, NamedTuple
from math import floor
from itertools import count

import module_ as module_
import _dafny as _dafny
import System_ as System_

# Module: RefundRules

class default__:
    def  __init__(self):
        pass

    @staticmethod
    def NeedsPerson(f):
        return (((((f).amount) > (default__.AUTO__CAP)) or (not((f).written))) or ((f).asksMoreThanBill)) or (not((f).brakeReleased))

    @staticmethod
    def Decide(f):
        if not((f).userIsInitiator):
            return (False, _dafny.SeqWithoutIsStrInference(map(_dafny.CodePoint, "initiator_revoked")))
        elif not((f).agentIsExecutor):
            return (False, _dafny.SeqWithoutIsStrInference(map(_dafny.CodePoint, "executor_revoked")))
        elif not((f).evidenceAuthorized):
            return (False, _dafny.SeqWithoutIsStrInference(map(_dafny.CodePoint, "evidence_revoked")))
        elif not((f).invoiceOpen):
            return (False, _dafny.SeqWithoutIsStrInference(map(_dafny.CodePoint, "invoice_not_open")))
        elif ((f).amount) <= (0):
            return (False, _dafny.SeqWithoutIsStrInference(map(_dafny.CodePoint, "non_positive_amount")))
        elif ((f).amount) > ((f).remaining):
            return (False, _dafny.SeqWithoutIsStrInference(map(_dafny.CodePoint, "exceeds_invoice_balance")))
        elif not((f).noOpenBankDispute):
            return (False, _dafny.SeqWithoutIsStrInference(map(_dafny.CodePoint, "open_bank_dispute")))
        elif default__.NeedsPerson(f):
            if not((f).validApproval):
                return (False, _dafny.SeqWithoutIsStrInference(map(_dafny.CodePoint, "missing_or_invalid_approval")))
            elif not((f).approverNotInitiator):
                return (False, _dafny.SeqWithoutIsStrInference(map(_dafny.CodePoint, "approver_is_initiator")))
            elif not((f).approverLive):
                return (False, _dafny.SeqWithoutIsStrInference(map(_dafny.CodePoint, "approver_revoked")))
            elif not((f).approverWithinLimit):
                return (False, _dafny.SeqWithoutIsStrInference(map(_dafny.CodePoint, "approver_over_limit")))
            elif ((f).amount) > (default__.TWO__PERSON):
                if not((f).validSecondApproval):
                    return (False, _dafny.SeqWithoutIsStrInference(map(_dafny.CodePoint, "second_approval_missing")))
                elif True:
                    return (True, _dafny.SeqWithoutIsStrInference(map(_dafny.CodePoint, "approved_by_two_people")))
            elif True:
                return (True, _dafny.SeqWithoutIsStrInference(map(_dafny.CodePoint, "approved_by_a_person")))
        elif not((f).withinBudget):
            return (False, _dafny.SeqWithoutIsStrInference(map(_dafny.CodePoint, "velocity_cap_exceeded")))
        elif True:
            return (True, _dafny.SeqWithoutIsStrInference(map(_dafny.CodePoint, "autonomous_sub_cap")))

    @_dafny.classproperty
    def AUTO__CAP(instance):
        return 50000
    @_dafny.classproperty
    def TWO__PERSON(instance):
        return 150000

class Facts:
    @classmethod
    def default(cls, ):
        return lambda: Facts_Facts(int(0), int(0), False, False, False, False, False, False, False, False, False, False, False, False, False, False)
    def __ne__(self, __o: object) -> bool:
        return not self.__eq__(__o)
    @property
    def is_Facts(self) -> bool:
        return isinstance(self, Facts_Facts)

class Facts_Facts(Facts, NamedTuple('Facts', [('amount', Any), ('remaining', Any), ('userIsInitiator', Any), ('agentIsExecutor', Any), ('evidenceAuthorized', Any), ('invoiceOpen', Any), ('withinBudget', Any), ('validApproval', Any), ('approverLive', Any), ('written', Any), ('asksMoreThanBill', Any), ('brakeReleased', Any), ('noOpenBankDispute', Any), ('approverNotInitiator', Any), ('approverWithinLimit', Any), ('validSecondApproval', Any)])):
    def __dafnystr__(self) -> str:
        return f'RefundRules.Facts.Facts({_dafny.string_of(self.amount)}, {_dafny.string_of(self.remaining)}, {_dafny.string_of(self.userIsInitiator)}, {_dafny.string_of(self.agentIsExecutor)}, {_dafny.string_of(self.evidenceAuthorized)}, {_dafny.string_of(self.invoiceOpen)}, {_dafny.string_of(self.withinBudget)}, {_dafny.string_of(self.validApproval)}, {_dafny.string_of(self.approverLive)}, {_dafny.string_of(self.written)}, {_dafny.string_of(self.asksMoreThanBill)}, {_dafny.string_of(self.brakeReleased)}, {_dafny.string_of(self.noOpenBankDispute)}, {_dafny.string_of(self.approverNotInitiator)}, {_dafny.string_of(self.approverWithinLimit)}, {_dafny.string_of(self.validSecondApproval)})'
    def __eq__(self, __o: object) -> bool:
        return isinstance(__o, Facts_Facts) and self.amount == __o.amount and self.remaining == __o.remaining and self.userIsInitiator == __o.userIsInitiator and self.agentIsExecutor == __o.agentIsExecutor and self.evidenceAuthorized == __o.evidenceAuthorized and self.invoiceOpen == __o.invoiceOpen and self.withinBudget == __o.withinBudget and self.validApproval == __o.validApproval and self.approverLive == __o.approverLive and self.written == __o.written and self.asksMoreThanBill == __o.asksMoreThanBill and self.brakeReleased == __o.brakeReleased and self.noOpenBankDispute == __o.noOpenBankDispute and self.approverNotInitiator == __o.approverNotInitiator and self.approverWithinLimit == __o.approverWithinLimit and self.validSecondApproval == __o.validSecondApproval
    def __hash__(self) -> int:
        return super().__hash__()

