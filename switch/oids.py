"""样例交换机的 OID 定义（与 app/oids.py 保持同构，独立成包便于分容器）。"""

SYS_NAME = (1, 3, 6, 1, 2, 1, 1, 5, 0)
SYS_UP_TIME = (1, 3, 6, 1, 2, 1, 1, 3, 0)

IF_HC_IN_OCTETS = (1, 3, 6, 1, 2, 1, 31, 1, 1, 1, 6)
IF_OPER_STATUS = (1, 3, 6, 1, 2, 1, 2, 2, 1, 8)
IF_HIGH_SPEED = (1, 3, 6, 1, 2, 1, 31, 1, 1, 1, 15)
IF_COUNTER_DISCONTINUITY_TIME = (1, 3, 6, 1, 2, 1, 31, 1, 1, 1, 19)

_ENTERPRISE = (1, 3, 6, 1, 4, 1, 99999)
SNL_IF_LAST_STATE_CHANGE = _ENTERPRISE + (1, 1)
SNL_BOOT_GENERATION = _ENTERPRISE + (2, 1, 0)

SYS_NAME_VALUE = "sample-switch-1 (pysnmp simulated)"
