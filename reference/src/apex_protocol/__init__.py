"""APEX Protocol reference implementation (specification v1.1.0).

Quick start::

    from apex_protocol.simulation import World
    world = World()
    view = world.initiator.pay(world.intent("150.00"))
    print(view.state, view.receipt)
"""

from .acceptor import Acceptor
from .config import TimingProfile
from .custodian import Custodian
from .drn import DisputeResolutionNode
from .errors import ApexError, ErrorCode
from .initiator import Initiator, PaymentIntent, TransactionView
from .messages import APEX_VERSION, MessageType
from .money import Amount
from .states import ExecState, LockState, TxState

__version__ = "1.1.0"

__all__ = [
    "APEX_VERSION",
    "Acceptor",
    "Amount",
    "ApexError",
    "Custodian",
    "DisputeResolutionNode",
    "ErrorCode",
    "ExecState",
    "Initiator",
    "LockState",
    "MessageType",
    "PaymentIntent",
    "TimingProfile",
    "TransactionView",
    "TxState",
]
