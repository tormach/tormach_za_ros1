import rospy

NODE_NAME = 'interpreter_process_node'


def _drop_inherited_master_connections():
    """
    The interpreter process is forked from the worker node and inherits its
    cached XML-RPC proxies, with their open keep-alive connection to the ROS
    master. Calls of both processes at the same time (each rospy log message
    looks up a parameter) then mix their requests and replies on that one
    socket: log messages are lost and a call may get the other's reply.
    """
    for proxy in list(rospy.core._xmlrpc_cache.values()):
        proxy('close')()  # closes this process's copy of the socket only
    rospy.core._xmlrpc_cache.clear()
    rospy.client._master_proxy = None
    rospy.client._param_server = None


class RosNodeInterface:
    def __init__(self):
        try:
            del rospy.names.get_mappings()[
                '__name'
            ]  # clean any name mappings for subprocess
        except KeyError:
            pass
        _drop_inherited_master_connections()
        rospy.init_node(NODE_NAME, anonymous=True)

    def shutdown(self):
        pass  # nothing to stop


class RosNodeInterfaceSingleton:
    """
    Singleton interface class to ROS node
    """

    _instance = None

    def __init__(self):
        if not RosNodeInterfaceSingleton._instance:
            RosNodeInterfaceSingleton._instance = RosNodeInterface()

    def __getattr__(self, item):
        return getattr(self._instance, item)
