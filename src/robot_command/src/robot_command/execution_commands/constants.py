SYNC_TIME = 0.001
# A planning request that has not finished after plan_timeout(n) is abandoned with an error. Guards
# against move_group never answering; generous, as long blended sequences take a while to plan.
PLAN_TIMEOUT_S = 60.0
PLAN_TIMEOUT_PER_ITEM_S = 2.0


def plan_timeout(n_items=1):
    """Planning timeout (s) for a request of n_items moves (a sequence) or one move."""
    return PLAN_TIMEOUT_S + PLAN_TIMEOUT_PER_ITEM_S * max(1, n_items)


# After Stop, how long to wait for move_group to confirm the cancelled planning request
STOP_PLANNING_WAIT_S = 5.0
