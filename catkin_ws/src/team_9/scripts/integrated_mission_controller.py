#!/usr/bin/env python3
# -*- coding: utf-8 -*-

import rospy
import numpy as np

from math import atan2, cos, pi, sin, sqrt
from geometry_msgs.msg import PointStamped, PoseStamped
from morai_msgs.msg import CtrlCmd
from nav_msgs.msg import Odometry, Path
from std_msgs.msg import Bool, Float32, Int32
from tf.transformations import euler_from_quaternion


class IntegratedMissionController:
    def __init__(self):
        rospy.init_node("integrated_mission_controller")

        self.local_path_topic = rospy.get_param("~local_path_topic", "/local_path")
        self.odom_topic = rospy.get_param("~odom_topic", "/odom")
        self.obstacle_topic = rospy.get_param("~obstacle_topic", "/confirmed_obstacle_positions")
        self.signal_topic = rospy.get_param("~signal_topic", "/yolo_detections")
        self.cmd_topic = rospy.get_param("~cmd_topic", "ctrl_cmd_0")
        self.planning_path_topic = rospy.get_param("~planning_path_topic", "/planning_path")

        self.require_start_signal = rospy.get_param("~require_start_signal", True)
        self.start_signal_ids = self._read_int_list_param("~start_signal_ids", [3])
        self.target_v = rospy.get_param("~target_v", 19.5)
        self.wheel_base = rospy.get_param("~wheel_base", 1.04)
        self.k_lfd = rospy.get_param("~k_lfd", 0.78)
        self.min_lfd = rospy.get_param("~min_lfd", 5.0)
        self.max_lfd = rospy.get_param("~max_lfd", 30.0)
        self.max_lfd_speed_kph = rospy.get_param("~max_lfd_speed_kph", 25.0)
        self.max_lfd_speed_mps = self.max_lfd_speed_kph / 3.6
        self.steering_rate_limit_deg = rospy.get_param("~steering_rate_limit_deg", 40.0)
        self.control_rate = rospy.get_param("~control_rate", 50.0)
        self.max_steer_deg = rospy.get_param("~max_steer_deg", 30.0)

        self.path_check_width = rospy.get_param("~path_check_width", 1.2)
        self.avoidance_start_distance = rospy.get_param("~avoidance_start_distance", 12.0)
        self.return_clear_distance = rospy.get_param("~return_clear_distance", 15.0)
        self.obstacle_timeout = rospy.get_param("~obstacle_timeout", 0.5)
        self.behind_angle_margin_deg = rospy.get_param("~behind_angle_margin_deg", 10.0)
        self.left_avoid_offset = rospy.get_param("~left_avoid_offset", 1.1)
        self.right_avoid_offset = rospy.get_param("~right_avoid_offset", -1.3)
        self.transition_distance = max(0.1, rospy.get_param("~transition_distance", 10.0))
        self.collision_check_width = rospy.get_param("~collision_check_width", 0.9)
        self.offset_rate_limit = rospy.get_param("~offset_rate_limit", 0.5)

        self.lidar_offset_x = rospy.get_param("~lidar_offset_x", 0.35)
        self.lidar_offset_y = rospy.get_param("~lidar_offset_y", 0.0)
        self.lidar_offset_z = rospy.get_param("~lidar_offset_z", 0.62)

        self.finish_x = rospy.get_param("~finish_x", 125.42)
        self.finish_y = rospy.get_param("~finish_y", -85.0)
        self.finish_tolerance = rospy.get_param("~finish_tolerance", 0.25)
        self.enable_finish_stop = rospy.get_param("~enable_finish_stop", True)

        self.enable_log = rospy.get_param("~enable_log", True)
        self.enable_debug_path = rospy.get_param("~enable_debug_path", True)

        self.local_path = None
        self.is_path = False
        self.is_odom = False
        self.is_started = not self.require_start_signal
        self.is_finished = False
        self.last_signal_stamp = rospy.Time(0)

        self.ego_x = 0.0
        self.ego_y = 0.0
        self.ego_yaw = 0.0
        self.current_v = 0.0
        self.current_v_kmh = 0.0
        self.current_steering = 0.0

        self.obstacles_map = []
        self.is_avoiding = False
        self.mode = "NORMAL"
        self.selected_offset = 0.0
        self.selected_side = "CENTER"
        self.current_offset = 0.0

        rospy.Subscriber(self.local_path_topic, Path, self.local_path_callback, queue_size=1)
        rospy.Subscriber(self.odom_topic, Odometry, self.odom_callback, queue_size=1)
        rospy.Subscriber(self.obstacle_topic, PointStamped, self.obstacle_callback, queue_size=10)
        rospy.Subscriber(self.signal_topic, Int32, self.signal_callback, queue_size=10)

        self.cmd_pub = rospy.Publisher(self.cmd_topic, CtrlCmd, queue_size=1)
        self.planning_path_pub = rospy.Publisher(self.planning_path_topic, Path, queue_size=1)
        self.left_path_pub = rospy.Publisher("/avoidance_path_left", Path, queue_size=1)
        self.right_path_pub = rospy.Publisher("/avoidance_path_right", Path, queue_size=1)
        self.obstacle_on_path_pub = rospy.Publisher("/obstacle_on_path", Bool, queue_size=1)
        self.avoidance_trigger_pub = rospy.Publisher("/avoidance_trigger", Bool, queue_size=1)
        self.return_to_path_pub = rospy.Publisher("/return_to_path", Bool, queue_size=1)
        self.obstacle_distance_pub = rospy.Publisher("/obstacle_distance", Float32, queue_size=1)
        self.obstacle_position_map_pub = rospy.Publisher("/obstacle_position_map", PointStamped, queue_size=10)

        rospy.loginfo("[integrated] Started")
        rospy.loginfo("[integrated] cmd_topic=%s target_v=%.1fkm/h", self.cmd_topic, self.target_v)
        rospy.loginfo("[integrated] start_signal_ids=%s require_start_signal=%s",
                      self.start_signal_ids, self.require_start_signal)

        self.main_loop()

    def _read_int_list_param(self, name, default):
        value = rospy.get_param(name, default)
        if isinstance(value, str):
            return [int(item.strip()) for item in value.split(",") if item.strip()]
        return [int(item) for item in value]

    def local_path_callback(self, msg):
        self.local_path = msg
        self.is_path = True

    def odom_callback(self, msg):
        self.ego_x = msg.pose.pose.position.x
        self.ego_y = msg.pose.pose.position.y

        vx = msg.twist.twist.linear.x
        vy = msg.twist.twist.linear.y
        self.current_v = sqrt(vx * vx + vy * vy)
        self.current_v_kmh = self.current_v * 3.6

        q = msg.pose.pose.orientation
        _, _, self.ego_yaw = euler_from_quaternion([q.x, q.y, q.z, q.w])
        self.is_odom = True

    def signal_callback(self, msg):
        if msg.data not in self.start_signal_ids:
            return

        self.last_signal_stamp = rospy.Time.now()
        if not self.is_started:
            rospy.loginfo("[integrated] YOLO start signal detected: %d", msg.data)
        self.is_started = True

    def obstacle_callback(self, msg):
        if not self.is_odom:
            return

        obs_map = self.transform_lidar_point_to_map(msg)
        self.obstacles_map.append({
            "point": obs_map,
            "stamp": rospy.Time.now()
        })
        self.obstacle_position_map_pub.publish(obs_map)

    def transform_lidar_point_to_map(self, msg):
        if msg.header.frame_id == "map":
            obs_map = PointStamped()
            obs_map.header.stamp = rospy.Time.now()
            obs_map.header.frame_id = "map"
            obs_map.point = msg.point
            return obs_map

        lidar_x = msg.point.x + self.lidar_offset_x
        lidar_y = msg.point.y + self.lidar_offset_y
        lidar_z = msg.point.z + self.lidar_offset_z

        obs_map = PointStamped()
        obs_map.header.stamp = rospy.Time.now()
        obs_map.header.frame_id = "map"
        obs_map.point.x = self.ego_x + cos(self.ego_yaw) * lidar_x - sin(self.ego_yaw) * lidar_y
        obs_map.point.y = self.ego_y + sin(self.ego_yaw) * lidar_x + cos(self.ego_yaw) * lidar_y
        obs_map.point.z = lidar_z
        return obs_map

    def remove_old_obstacles(self):
        now = rospy.Time.now()
        self.obstacles_map = [
            obs for obs in self.obstacles_map
            if (now - obs["stamp"]).to_sec() <= self.obstacle_timeout
        ]

    def calc_distance_from_ego(self, point):
        dx = point.x - self.ego_x
        dy = point.y - self.ego_y
        return sqrt(dx * dx + dy * dy)

    def is_behind_ego(self, point):
        dx = point.x - self.ego_x
        dy = point.y - self.ego_y
        dist = sqrt(dx * dx + dy * dy)
        if dist < 1e-3:
            return False

        heading_x = cos(self.ego_yaw)
        heading_y = sin(self.ego_yaw)
        cos_angle = (dx * heading_x + dy * heading_y) / dist
        margin_cos = -cos(self.behind_angle_margin_deg * pi / 180.0)
        return cos_angle < margin_cos

    def calc_min_distance_to_path(self, point, max_check_distance):
        if self.local_path is None or len(self.local_path.poses) == 0:
            return float("inf")

        min_dist = float("inf")
        for pose in self.local_path.poses:
            path_x = pose.pose.position.x
            path_y = pose.pose.position.y

            path_dist_from_ego = sqrt(
                (path_x - self.ego_x) ** 2 +
                (path_y - self.ego_y) ** 2
            )
            if path_dist_from_ego > max_check_distance:
                continue

            dist = sqrt((path_x - point.x) ** 2 + (path_y - point.y) ** 2)
            if dist < min_dist:
                min_dist = dist

        return min_dist

    def decide_obstacle_state(self):
        self.remove_old_obstacles()

        obstacle_on_path = False
        avoidance_trigger = False
        return_to_path = False
        nearest_distance = float("inf")
        nearest_path_distance = float("inf")

        if not self.is_path or not self.is_odom:
            self.publish_decision(False, False, False, float("inf"))
            return False, False, False, nearest_distance, nearest_path_distance

        max_check_distance = max(self.avoidance_start_distance, self.return_clear_distance)

        for obs in self.obstacles_map:
            point = obs["point"].point
            if self.is_behind_ego(point):
                continue

            distance_from_ego = self.calc_distance_from_ego(point)
            if distance_from_ego > max_check_distance:
                continue

            min_path_dist = self.calc_min_distance_to_path(point, max_check_distance)

            if distance_from_ego < nearest_distance:
                nearest_distance = distance_from_ego
                nearest_path_distance = min_path_dist

            if min_path_dist <= self.path_check_width:
                obstacle_on_path = True
                if distance_from_ego <= self.avoidance_start_distance:
                    avoidance_trigger = True

        if avoidance_trigger:
            self.is_avoiding = True

        if self.is_avoiding:
            path_blocked_for_return = False
            for obs in self.obstacles_map:
                point = obs["point"].point
                if self.is_behind_ego(point):
                    continue

                if self.calc_distance_from_ego(point) > self.return_clear_distance:
                    continue

                min_path_dist = self.calc_min_distance_to_path(point, self.return_clear_distance)
                if min_path_dist <= self.path_check_width:
                    path_blocked_for_return = True
                    break

            if not path_blocked_for_return:
                return_to_path = True
                self.is_avoiding = False

        self.publish_decision(obstacle_on_path, avoidance_trigger, return_to_path, nearest_distance)
        return obstacle_on_path, avoidance_trigger, return_to_path, nearest_distance, nearest_path_distance

    def publish_decision(self, obstacle_on_path, avoidance_trigger, return_to_path, obstacle_distance):
        self.obstacle_on_path_pub.publish(Bool(data=obstacle_on_path))
        self.avoidance_trigger_pub.publish(Bool(data=avoidance_trigger))
        self.return_to_path_pub.publish(Bool(data=return_to_path))
        self.obstacle_distance_pub.publish(
            Float32(data=-1.0 if obstacle_distance == float("inf") else obstacle_distance)
        )

    def calc_path_length_list(self, path):
        length_list = [0.0]
        for i in range(1, len(path.poses)):
            prev = path.poses[i - 1].pose.position
            curr = path.poses[i].pose.position
            length_list.append(length_list[-1] + sqrt((curr.x - prev.x) ** 2 + (curr.y - prev.y) ** 2))
        return length_list

    def smooth_step(self, ratio):
        if ratio <= 0.0:
            return 0.0
        if ratio >= 1.0:
            return 1.0
        return 3.0 * ratio * ratio - 2.0 * ratio * ratio * ratio

    def generate_offset_path(self, ref_path, offset):
        if ref_path is None or len(ref_path.poses) < 2 or abs(offset) < 0.001:
            return ref_path

        out_path = Path()
        out_path.header.stamp = rospy.Time.now()
        out_path.header.frame_id = ref_path.header.frame_id
        length_list = self.calc_path_length_list(ref_path)

        for i, stamped_pose in enumerate(ref_path.poses):
            pose = stamped_pose.pose.position
            if i < len(ref_path.poses) - 1:
                next_pose = ref_path.poses[i + 1].pose.position
                theta = atan2(next_pose.y - pose.y, next_pose.x - pose.x)
            else:
                prev_pose = ref_path.poses[i - 1].pose.position
                theta = atan2(pose.y - prev_pose.y, pose.x - prev_pose.x)

            curr_offset = offset * self.smooth_step(length_list[i] / self.transition_distance)
            new_pose = PoseStamped()
            new_pose.header = out_path.header
            new_pose.pose.position.x = pose.x + curr_offset * -sin(theta)
            new_pose.pose.position.y = pose.y + curr_offset * cos(theta)
            new_pose.pose.position.z = 0.0
            new_pose.pose.orientation.w = 1.0
            out_path.poses.append(new_pose)

        return out_path

    def calc_min_dist_path_to_obstacles(self, path):
        if path is None or len(path.poses) == 0 or len(self.obstacles_map) == 0:
            return float("inf")

        min_dist = float("inf")
        for obs in self.obstacles_map:
            point = obs["point"].point
            for pose in path.poses:
                px = pose.pose.position.x
                py = pose.pose.position.y
                dist = sqrt((px - point.x) ** 2 + (py - point.y) ** 2)
                if dist < min_dist:
                    min_dist = dist
        return min_dist

    def get_nearest_obstacle_side(self):
        if self.local_path is None or len(self.local_path.poses) < 6 or len(self.obstacles_map) == 0:
            return "CENTER"

        p0 = self.local_path.poses[0].pose.position
        p5 = self.local_path.poses[5].pose.position
        theta = atan2(p5.y - p0.y, p5.x - p0.x)

        nearest_point = None
        nearest_dist = float("inf")
        for obs in self.obstacles_map:
            point = obs["point"].point
            dist = sqrt((point.x - p0.x) ** 2 + (point.y - p0.y) ** 2)
            if dist < nearest_dist:
                nearest_dist = dist
                nearest_point = point

        if nearest_point is None:
            return "CENTER"

        dx = nearest_point.x - p0.x
        dy = nearest_point.y - p0.y
        local_y = -sin(theta) * dx + cos(theta) * dy

        if local_y > 0.2:
            return "LEFT"
        if local_y < -0.2:
            return "RIGHT"
        return "CENTER"

    def select_avoidance_path(self):
        left_path = self.generate_offset_path(self.local_path, self.left_avoid_offset)
        right_path = self.generate_offset_path(self.local_path, self.right_avoid_offset)

        if self.enable_debug_path:
            self.left_path_pub.publish(left_path)
            self.right_path_pub.publish(right_path)

        left_min_dist = self.calc_min_dist_path_to_obstacles(left_path)
        right_min_dist = self.calc_min_dist_path_to_obstacles(right_path)

        obstacle_side = self.get_nearest_obstacle_side()
        preferred_side = "RIGHT" if obstacle_side == "LEFT" else "LEFT"

        left_safe = left_min_dist > self.collision_check_width
        right_safe = right_min_dist > self.collision_check_width

        if preferred_side == "LEFT":
            if left_safe:
                return self.left_avoid_offset, "LEFT"
            if right_safe:
                return self.right_avoid_offset, "RIGHT"
        else:
            if right_safe:
                return self.right_avoid_offset, "RIGHT"
            if left_safe:
                return self.left_avoid_offset, "LEFT"

        if left_min_dist >= right_min_dist:
            return self.left_avoid_offset, "LEFT"
        return self.right_avoid_offset, "RIGHT"

    def update_planning_path(self):
        obstacle_on_path, avoidance_trigger, return_to_path, nearest_distance, nearest_path_distance = (
            self.decide_obstacle_state()
        )

        if self.local_path is None:
            return None, obstacle_on_path, nearest_distance, nearest_path_distance

        if self.mode == "NORMAL" and avoidance_trigger:
            self.selected_offset, self.selected_side = self.select_avoidance_path()
            self.mode = "AVOIDING"
        elif self.mode == "AVOIDING" and return_to_path:
            self.selected_offset = 0.0
            self.selected_side = "CENTER"
            self.mode = "NORMAL"

        target_offset = self.selected_offset if self.mode == "AVOIDING" else 0.0
        max_step = self.offset_rate_limit / max(self.control_rate, 1.0)
        delta = target_offset - self.current_offset
        if abs(delta) <= max_step:
            self.current_offset = target_offset
        else:
            self.current_offset += max_step if delta > 0.0 else -max_step

        planning_path = self.generate_offset_path(self.local_path, self.current_offset)
        self.planning_path_pub.publish(planning_path)
        return planning_path, obstacle_on_path, nearest_distance, nearest_path_distance

    def normalize_angle(self, angle):
        while angle > pi:
            angle -= 2.0 * pi
        while angle < -pi:
            angle += 2.0 * pi
        return angle

    def distance_to_finish(self):
        return sqrt((self.ego_x - self.finish_x) ** 2 + (self.ego_y - self.finish_y) ** 2)

    def make_stop_cmd(self):
        self.current_steering = 0.0
        cmd = CtrlCmd()
        cmd.longlCmdType = 2
        cmd.velocity = 0.0
        cmd.accel = 0.0
        cmd.brake = 1.0
        cmd.steering = 0.0
        return cmd

    def make_drive_cmd(self, path):
        cmd = CtrlCmd()
        cmd.longlCmdType = 2
        cmd.accel = 0.0
        cmd.brake = 0.0

        v_for_lfd = min(self.current_v, self.max_lfd_speed_mps)
        lfd = self.k_lfd * max(v_for_lfd * 3.6, 1.0)
        lfd = max(self.min_lfd, min(lfd, self.max_lfd))

        nearest_idx = 0
        min_dist = float("inf")
        for i, pose in enumerate(path.poses):
            px = pose.pose.position.x
            py = pose.pose.position.y
            dist = sqrt((px - self.ego_x) ** 2 + (py - self.ego_y) ** 2)
            if dist < min_dist:
                min_dist = dist
                nearest_idx = i

        target_idx = -1
        target_local_x = None
        target_local_y = None

        for i in range(nearest_idx, len(path.poses)):
            point = path.poses[i].pose.position
            dx = point.x - self.ego_x
            dy = point.y - self.ego_y
            local_x = cos(self.ego_yaw) * dx + sin(self.ego_yaw) * dy
            local_y = -sin(self.ego_yaw) * dx + cos(self.ego_yaw) * dy
            if local_x <= 0.0:
                continue

            if sqrt(local_x * local_x + local_y * local_y) >= lfd:
                target_idx = i
                target_local_x = local_x
                target_local_y = local_y
                break

        if target_idx == -1:
            return self.make_stop_cmd(), nearest_idx, -1, lfd, 0.0

        alpha = atan2(target_local_y, target_local_x)
        target_steering = atan2(2.0 * self.wheel_base * sin(alpha), lfd)
        max_steer = self.max_steer_deg * pi / 180.0
        target_steering = float(np.clip(target_steering, -max_steer, max_steer))

        max_step = (self.steering_rate_limit_deg * pi / 180.0) / self.control_rate
        delta = target_steering - self.current_steering
        if abs(delta) <= max_step:
            self.current_steering = target_steering
        else:
            self.current_steering += max_step if delta > 0.0 else -max_step

        cmd.velocity = self.target_v
        cmd.steering = self.current_steering
        return cmd, nearest_idx, target_idx, lfd, target_steering

    def main_loop(self):
        rate = rospy.Rate(self.control_rate)

        while not rospy.is_shutdown():
            planning_path, obstacle_on_path, nearest_distance, nearest_path_distance = self.update_planning_path()

            wait_for_inputs = (
                planning_path is None or
                len(planning_path.poses) == 0 or
                not self.is_odom
            )

            if wait_for_inputs:
                self.cmd_pub.publish(self.make_stop_cmd())
                rospy.loginfo_throttle(
                    1.0,
                    "[integrated] waiting: path=%s odom=%s" % (self.is_path, self.is_odom)
                )
                rate.sleep()
                continue

            finish_dist = self.distance_to_finish()
            if self.enable_finish_stop and (finish_dist <= self.finish_tolerance or self.is_finished):
                self.is_finished = True
                self.cmd_pub.publish(self.make_stop_cmd())
                rospy.loginfo_throttle(
                    1.0,
                    "[integrated] FINISH HOLD: dist=%.3fm tolerance=%.2fm" %
                    (finish_dist, self.finish_tolerance)
                )
                rate.sleep()
                continue

            if not self.is_started:
                self.cmd_pub.publish(self.make_stop_cmd())
                rospy.loginfo_throttle(
                    1.0,
                    "[integrated] red-light wait: waiting YOLO class %s" % self.start_signal_ids
                )
                rate.sleep()
                continue

            cmd, nearest_idx, target_idx, lfd, target_steering = self.make_drive_cmd(planning_path)
            self.cmd_pub.publish(cmd)

            if self.enable_log:
                nearest_text = "None" if nearest_distance == float("inf") else "%.2fm" % nearest_distance
                path_text = "None" if nearest_path_distance == float("inf") else "%.2fm" % nearest_path_distance
                rospy.loginfo_throttle(
                    0.5,
                    "\n========== Integrated Mission ==========\n"
                    "started          : %s\n"
                    "mode             : %s / side=%s / offset=%.2fm\n"
                    "obstacle_on_path : %s / nearest=%s / path_dist=%s\n"
                    "finish_dist      : %.3fm\n"
                    "velocity         : target=%.1fkm/h current=%.1fkm/h\n"
                    "pure_pursuit     : lfd=%.2fm nearest=%d target=%d steering=%.1fdeg\n"
                    "========================================"
                    % (
                        self.is_started,
                        self.mode,
                        self.selected_side,
                        self.current_offset,
                        obstacle_on_path,
                        nearest_text,
                        path_text,
                        finish_dist,
                        self.target_v,
                        self.current_v_kmh,
                        lfd,
                        nearest_idx,
                        target_idx,
                        target_steering * 180.0 / pi,
                    )
                )

            rate.sleep()


if __name__ == "__main__":
    try:
        IntegratedMissionController()
    except rospy.ROSInterruptException:
        pass
