from app.models.user import User, UserRole
from app.models.robot import Robot, RobotStatus, RobotStatusHistory
from app.models.map import Business, Area, RobotMap, MapPOI, MapLine, MapPolygon
from app.models.alarm_log import AlarmLog
from app.models.activity_log import ActivityLog
from app.models.task import TaskRoute, TaskRouteWaypoint, ScheduledTask, TaskHistory
from app.models.dispatch import DispatchSession, TabletSlot, JobPoint, DispatchJobLog
from app.models.slim import SlimMapBundle, SlimMapLink
