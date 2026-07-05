#!/usr/bin/env python3
# -*- coding: utf-8 -*-

from math import atan2, cos, sin, sqrt

import rospkg
import rospy
from geometry_msgs.msg import PointStamped, PoseStamped
from nav_msgs.msg import Odometry, Path
from tf.transformations import euler_from_quaternion
from std_msgs.msg import String


class MidtermLocalPathPlanner:
    def __init__(self):
        rospy.init_node("midterm_local_path_planner")

        self.path_file = rospy.get_param("~path_file", "path.txt")
        self.odom_topic = rospy.get_param("~odom_topic", "/odom")
        self.obstacle_topic = rospy.get_param(
            "~obstacle_topic",
            "/midterm/confirmed_obstacles",
        )
        self.global_path_topic = rospy.get_param(
            "~global_path_topic",
            "/midterm/global_path",
        )
        self.local_path_topic = rospy.get_param(
            "~local_path_topic",
            "/midterm/local_path",
        )
        self.planning_path_topic = rospy.get_param(
            "~planning_path_topic",
            "/planning_path",
        )

        self.local_path_size = rospy.get_param("~local_path_size", 120)
        self.publish_rate = rospy.get_param("~publish_rate", 30.0)
        self.relocalize_distance = rospy.get_param("~relocalize_distance", 8.0)
        self.obstacle_timeout = rospy.get_param("~obstacle_timeout", 0.6)
        self.obstacle_merge_distance = rospy.get_param("~obstacle_merge_distance", 0.7)
        self.path_check_width = rospy.get_param("~path_check_width", 1.15)
        self.avoidance_start_distance = rospy.get_param(
            "~avoidance_start_distance",
            18.0,
        )
        self.return_clear_distance = rospy.get_param("~return_clear_distance", 20.0)
        self.left_avoid_offset = rospy.get_param("~left_avoid_offset", 1.8)
        self.right_avoid_offset = rospy.get_param("~right_avoid_offset", -1.8)
        self.avoid_prepare_distance = rospy.get_param("~avoid_prepare_distance", 8.0)
        self.obstacle_margin_distance = rospy.get_param(
            "~obstacle_margin_distance",
            1.5,
        )
        self.obstacle_clearance_distance = rospy.get_param(
            "~obstacle_clearance_distance",
            6.0,
        )
        self.transition_distance = max(
            0.1,
            rospy.get_param("~transition_distance", 5.0),
        )
        self.return_transition_distance = max(
            0.1,
            rospy.get_param("~return_transition_distance", 8.0),
        )
        self.collision_check_width = rospy.get_param("~collision_check_width", 1.0)
        self.avoidance_hold_time = rospy.get_param("~avoidance_hold_time", 0.6)
        self.return_hold_time = rospy.get_param("~return_hold_time", 1.5)
        self.preferred_side = rospy.get_param("~preferred_side", "left").lower()
        self.obstacle_y_sign = rospy.get_param("~obstacle_y_sign", 1.0)
        self.vehicle_half_width = rospy.get_param("~vehicle_half_width", 0.55)
        self.obstacle_radius_y = rospy.get_param("~obstacle_radius_y", 0.75)
        self.obstacle_front_margin = rospy.get_param("~obstacle_front_margin", 1.8)
        self.obstacle_rear_margin = rospy.get_param("~obstacle_rear_margin", 2.5)
        self.side_clearance_margin = rospy.get_param("~side_clearance_margin", 0.25)
        self.obstacle_lateral_deadband = rospy.get_param("~obstacle_lateral_deadband", 0.05)
        self.enable_log = rospy.get_param("~enable_log", True)
        self.enable_path_smoothing = rospy.get_param("~enable_path_smoothing", True)
        self.smoothing_window = rospy.get_param("~smoothing_window", 9)
        self.smoothing_iterations = rospy.get_param("~smoothing_iterations", 2)

        self.global_points = self.load_path()
        self.global_path_msg = self.build_path(self.global_points)
        self.planning_mode_topic = rospy.get_param(
            "~planning_mode_topic",
            "/midterm/planning_mode",
        )

        self.enable_path_smoothing = rospy.get_param("~enable_path_smoothing", True)
        self.smoothing_window = rospy.get_param("~smoothing_window", 7)
        self.smoothing_iterations = rospy.get_param("~smoothing_iterations", 2)

        self.ego_x = 0.0
        self.ego_y = 0.0
        self.ego_yaw = 0.0
        self.has_odom = False
        self.prev_waypoint = 0
        self.obstacles = []

        self.mode = "NORMAL"
        self.selected_offset = 0.0
        self.selected_side = "CENTER"
        self.return_offset = 0.0
        self.active_obstacle_s = None
        self.last_avoidance_trigger_time = rospy.Time(0)
        self.return_start_time = rospy.Time(0)

        self.global_path_pub = rospy.Publisher(
            self.global_path_topic,
            Path,
            queue_size=1,
        )
        self.local_path_pub = rospy.Publisher(
            self.local_path_topic,
            Path,
            queue_size=1,
        )
        self.planning_path_pub = rospy.Publisher(
            self.planning_path_topic,
            Path,
            queue_size=1,
        )
        self.planning_mode_pub = rospy.Publisher(
            self.planning_mode_topic,
            String,
            queue_size=1,
        )

        rospy.Subscriber(self.odom_topic, Odometry, self.odom_callback, queue_size=1)
        rospy.Subscriber(
            self.obstacle_topic,
            PointStamped,
            self.obstacle_callback,
            queue_size=20,
        )

        rospy.loginfo(
            "[midterm_local_path] path_points=%d planning=%s obstacle_frame=base_link",
            len(self.global_points),
            self.planning_path_topic,
        )
        self.main_loop()

    def load_path(self):
        rospack = rospkg.RosPack()
        pkg_path = rospack.get_path("team_9")
        full_path = self.path_file
        if not full_path.startswith("/"):
            full_path = pkg_path + "/path/" + self.path_file

        points = []
        with open(full_path, "r") as path_file:
            for line in path_file:
                tokens = line.split()
                if len(tokens) < 2:
                    continue
                points.append((float(tokens[0]), float(tokens[1])))

        if not points:
            raise RuntimeError("path file has no valid points: %s" % full_path)
        return points

    def odom_callback(self, msg):
        self.ego_x = msg.pose.pose.position.x
        self.ego_y = msg.pose.pose.position.y
        q = msg.pose.pose.orientation
        _, _, self.ego_yaw = euler_from_quaternion([q.x, q.y, q.z, q.w])
        self.has_odom = True

    def obstacle_callback(self, msg):
        # midterm_lidar_obstacle_detector publishes obstacle positions in base_link.
        now = rospy.Time.now()
        local_x = msg.point.x
        local_y = self.obstacle_y_sign * msg.point.y

        for obs in self.obstacles:
            dist = sqrt((obs["x"] - local_x) ** 2 + (obs["y"] - local_y) ** 2)
            if dist <= self.obstacle_merge_distance:
                obs["x"] = 0.5 * obs["x"] + 0.5 * local_x
                obs["y"] = 0.5 * obs["y"] + 0.5 * local_y
                obs["stamp"] = now
                return

        self.obstacles.append({"x": local_x, "y": local_y, "stamp": now})

    def remove_old_obstacles(self):
        now = rospy.Time.now()
        self.obstacles = [
            obs
            for obs in self.obstacles
            if (now - obs["stamp"]).to_sec() <= self.obstacle_timeout
        ]

    def nearest_waypoint_in_range(self, start_idx, end_idx):
        best_idx = self.prev_waypoint
        best_dist = float("inf")
        for idx in range(start_idx, end_idx):
            px, py = self.global_points[idx]
            dist = (self.ego_x - px) ** 2 + (self.ego_y - py) ** 2
            if dist < best_dist:
                best_dist = dist
                best_idx = idx
        return best_idx, best_dist

    def find_current_waypoint(self):
        if not self.global_points:
            return 0

        start_idx = max(0, self.prev_waypoint - 30)
        end_idx = min(len(self.global_points), self.prev_waypoint + 140)
        if self.prev_waypoint <= 0:
            start_idx = 0
            end_idx = len(self.global_points)

        best_idx, best_dist = self.nearest_waypoint_in_range(start_idx, end_idx)

        if sqrt(best_dist) > self.relocalize_distance:
            best_idx, best_dist = self.nearest_waypoint_in_range(
                0,
                len(self.global_points),
            )
            rospy.logwarn_throttle(
                1.0,
                "[midterm_local_path] relocalized wp=%d dist=%.2fm",
                best_idx,
                sqrt(best_dist),
            )

        self.prev_waypoint = best_idx
        return best_idx

    def get_local_points(self, current_waypoint):
        end_idx = min(
            len(self.global_points),
            current_waypoint + self.local_path_size,
        )
        return self.global_points[current_waypoint:end_idx]

    def calc_length_list(self, points):
        lengths = [0.0]
        for idx in range(1, len(points)):
            px, py = points[idx - 1]
            cx, cy = points[idx]
            lengths.append(lengths[-1] + sqrt((cx - px) ** 2 + (cy - py) ** 2))
        return lengths

    def smooth_step(self, ratio):
        if ratio <= 0.0:
            return 0.0
        if ratio >= 1.0:
            return 1.0
        return 3.0 * ratio * ratio - 2.0 * ratio * ratio * ratio

    def smooth_points(self, points):
        if not self.enable_path_smoothing:
            return points

        if len(points) < 5:
            return points

        window = int(self.smoothing_window)
        if window < 3:
            return points
        if window % 2 == 0:
            window += 1

        half = window // 2
        smoothed = list(points)

        for _ in range(int(self.smoothing_iterations)):
            new_points = []
            for i in range(len(smoothed)):
                if i < half or i >= len(smoothed) - half:
                    new_points.append(smoothed[i])
                    continue

                sx = 0.0
                sy = 0.0
                count = 0

                for j in range(i - half, i + half + 1):
                    sx += smoothed[j][0]
                    sy += smoothed[j][1]
                    count += 1

                new_points.append((sx / count, sy / count))

            smoothed = new_points

        return smoothed

    def heading_at(self, points, idx):
        if len(points) < 2:
            return self.ego_yaw
        if idx < len(points) - 1:
            px, py = points[idx]
            nx, ny = points[idx + 1]
            return atan2(ny - py, nx - px)
        px, py = points[idx - 1]
        cx, cy = points[idx]
        return atan2(cy - py, cx - px)

    def map_to_ego(self, px, py):
        dx = px - self.ego_x
        dy = py - self.ego_y
        local_x = cos(self.ego_yaw) * dx + sin(self.ego_yaw) * dy
        local_y = -sin(self.ego_yaw) * dx + cos(self.ego_yaw) * dy
        return local_x, local_y

    def apply_offset_profile(self, points, offset_fn):
        if len(points) < 2:
            return list(points)

        lengths = self.calc_length_list(points)
        out = []
        for idx, (px, py) in enumerate(points):
            heading = self.heading_at(points, idx)
            offset = offset_fn(lengths[idx])
            out.append(
                (
                    px + offset * -sin(heading),
                    py + offset * cos(heading),
                )
            )
        return out

    def generate_avoidance_points(self, points, offset, obstacle_s):
        if len(points) < 2 or abs(offset) < 0.001:
            return list(points)

        obstacle_s = max(0.0, obstacle_s)
        front_s = max(0.0, obstacle_s - self.obstacle_front_margin)
        rear_s = obstacle_s + self.obstacle_rear_margin
        start_s = max(0.0, front_s - self.avoid_prepare_distance)
        full_s = max(start_s + 0.1, front_s)
        clear_s = max(full_s + 0.1, obstacle_s + self.obstacle_clearance_distance)
        return_end_s = clear_s + self.return_transition_distance

        def offset_fn(s):
            if s < start_s:
                return 0.0
            if s < full_s:
                return offset * self.smooth_step((s - start_s) / (full_s - start_s))
            if s < clear_s:
                return offset
            if s < return_end_s:
                ratio = (s - clear_s) / (return_end_s - clear_s)
                return offset * (1.0 - self.smooth_step(ratio))
            return 0.0

        return self.apply_offset_profile(points, offset_fn)

    def generate_return_points(self, points, offset):
        if len(points) < 2 or abs(offset) < 0.001:
            return list(points)

        def offset_fn(s):
            return offset * (1.0 - self.smooth_step(s / self.return_transition_distance))

        return self.apply_offset_profile(points, offset_fn)

    def collect_obstacle_candidates(self):
        self.remove_old_obstacles()
        max_check_distance = max(
            self.avoidance_start_distance,
            self.return_clear_distance,
        )
        candidates = []

        for obs in self.obstacles:
            local_x = obs["x"]
            local_y = obs["y"]
            if local_x < -1.0 or local_x > max_check_distance:
                continue
            ego_dist = sqrt(local_x * local_x + local_y * local_y)
            effective_check_width = (self.path_check_width + self.obstacle_radius_y + self.vehicle_half_width)
            if abs(local_y) <= effective_check_width:
                candidates.append(
                    {
                        "obs": obs,
                        "s": max(0.0, local_x),
                        "lateral": local_y,
                        "path_dist": abs(local_y),
                        "ego_dist": ego_dist,
                    }
                )

        candidates.sort(key=lambda item: item["s"])
        return candidates

    def path_clearance(self, points):
        if not self.obstacles or not points:
            return float("inf")

        min_dist = float("inf")
        max_check_distance = max(
            self.avoidance_start_distance,
            self.return_clear_distance,
        )
        for obs in self.obstacles:
            if obs["x"] < -1.0 or obs["x"] > max_check_distance:
                continue
            for px, py in points:
                path_x, path_y = self.map_to_ego(px, py)
                dist = sqrt((path_x - obs["x"]) ** 2 + (path_y - obs["y"]) ** 2)
                if dist < min_dist:
                    min_dist = dist
        return min_dist

    # def preferred_offset_order(self, active_obstacle):
    #     lateral = active_obstacle["lateral"] if active_obstacle is not None else 0.0
    #     if lateral > 0.2:
    #         preferred = "RIGHT"
    #     elif lateral < -0.2:
    #         preferred = "LEFT"
    #     else:
    #         preferred = self.preferred_side.upper()

    #     if preferred == "LEFT":
    #         return [
    #             (self.left_avoid_offset, "LEFT"),
    #             (self.right_avoid_offset, "RIGHT"),
    #         ]
    #     return [
    #         (self.right_avoid_offset, "RIGHT"),
    #         (self.left_avoid_offset, "LEFT"),
    #     ]
    def preferred_offset_order(self, active_obstacle):
        lateral = active_obstacle["lateral"] if active_obstacle is not None else 0.0
        deadband = self.obstacle_lateral_deadband

        # ROS base_link 기준 local_y > 0: 장애물이 차량 왼쪽
        # 왼쪽 장애물은 오른쪽으로 회피
        if lateral > deadband:
            return [
                (self.right_avoid_offset, "RIGHT"),
                (self.left_avoid_offset, "LEFT"),
            ]

        # local_y < 0: 장애물이 차량 오른쪽
        # 오른쪽 장애물은 왼쪽으로 회피
        if lateral < -deadband:
            return [
                (self.left_avoid_offset, "LEFT"),
                (self.right_avoid_offset, "RIGHT"),
            ]

        # 거의 중앙이면 기본 선호 방향 사용
        if self.preferred_side.upper() == "RIGHT":
            return [
                (self.right_avoid_offset, "RIGHT"),
                (self.left_avoid_offset, "LEFT"),
            ]

        return [
            (self.left_avoid_offset, "LEFT"),
            (self.right_avoid_offset, "RIGHT"),
        ]

    def select_avoidance_offset(self, local_points, active_obstacle):
        obstacle_s = (
            active_obstacle["s"]
            if active_obstacle is not None
            else self.avoidance_start_distance * 0.5
        )

        candidates = []
        for offset, side in self.preferred_offset_order(active_obstacle):
            avoidance_points = self.generate_avoidance_points(
                local_points,
                offset,
                obstacle_s,
            )
            clearance = self.path_clearance(avoidance_points)
            candidates.append((offset, side, clearance))
            if clearance > self.collision_check_width:
                return offset, side

        candidates.sort(key=lambda item: item[2], reverse=True)
        return candidates[0][0], candidates[0][1]

    def decide_obstacle_state(self):
        candidates = self.collect_obstacle_candidates()
        if not candidates:
            return False, False, False, float("inf"), float("inf"), None

        active = candidates[0]
        obstacle_on_path = True
        avoidance_trigger = active["s"] <= self.avoidance_start_distance
        return_blocked = any(
            candidate["s"] <= self.return_clear_distance for candidate in candidates
        )
        return (
            obstacle_on_path,
            avoidance_trigger,
            return_blocked,
            active["ego_dist"],
            active["path_dist"],
            active,
        )

    def enter_avoidance(self, local_points, active_obstacle):
        self.selected_offset, self.selected_side = self.select_avoidance_offset(
            local_points,
            active_obstacle,
        )
        self.active_obstacle_s = (
            active_obstacle["s"]
            if active_obstacle is not None
            else self.avoidance_start_distance * 0.5
        )
        self.mode = "AVOIDING"

    def enter_returning(self):
        self.return_offset = self.selected_offset
        self.selected_offset = 0.0
        self.selected_side = "CENTER"
        self.return_start_time = rospy.Time.now()
        self.mode = "RETURNING"

    def update_mode(self, local_points, avoidance_trigger, return_blocked, active_obstacle):
        now = rospy.Time.now()
        if avoidance_trigger:
            self.last_avoidance_trigger_time = now
            if active_obstacle is not None:
                self.active_obstacle_s = active_obstacle["s"]

        if self.mode == "NORMAL":
            if avoidance_trigger:
                self.enter_avoidance(local_points, active_obstacle)
        elif self.mode == "AVOIDING":
            if active_obstacle is not None:
                self.active_obstacle_s = active_obstacle["s"]
            hold_elapsed = (now - self.last_avoidance_trigger_time).to_sec()
            if not return_blocked and hold_elapsed >= self.avoidance_hold_time:
                self.enter_returning()
        elif self.mode == "RETURNING":
            if avoidance_trigger:
                self.enter_avoidance(local_points, active_obstacle)
            elif (now - self.return_start_time).to_sec() >= self.return_hold_time:
                self.return_offset = 0.0
                self.mode = "NORMAL"

    def build_path(self, points):
        path = Path()
        path.header.stamp = rospy.Time.now()
        path.header.frame_id = "map"
        for px, py in points:
            pose = PoseStamped()
            pose.header = path.header
            pose.pose.position.x = px
            pose.pose.position.y = py
            pose.pose.position.z = 0.0
            pose.pose.orientation.w = 1.0
            path.poses.append(pose)
        return path

    def smooth_points(self, points):
        if not self.enable_path_smoothing:
            return list(points)

        if len(points) < 5:
            return list(points)

        window = int(self.smoothing_window)
        if window < 3:
            return list(points)
        if window % 2 == 0:
            window += 1

        half = window // 2
        smoothed = list(points)

        for _ in range(int(self.smoothing_iterations)):
            new_points = []
            for i in range(len(smoothed)):
                # 시작/끝은 유지해서 현재 위치와 끝점이 과하게 밀리지 않게 함
                if i < half or i >= len(smoothed) - half:
                    new_points.append(smoothed[i])
                    continue

                sx = 0.0
                sy = 0.0
                count = 0

                for j in range(i - half, i + half + 1):
                    sx += smoothed[j][0]
                    sy += smoothed[j][1]
                    count += 1

                new_points.append((sx / count, sy / count))

            smoothed = new_points

        return smoothed

    def build_planning_points(self, local_points):
        if self.mode == "AVOIDING":
            obstacle_s = (
                self.active_obstacle_s
                if self.active_obstacle_s is not None
                else self.avoidance_start_distance * 0.5
            )
            points = self.generate_avoidance_points(
                local_points,
                self.selected_offset,
                obstacle_s,
            )
            return self.smooth_points(points), "LOCAL"

        if self.mode == "RETURNING":
            points = self.generate_return_points(local_points, self.return_offset)
            return self.smooth_points(points), "LOCAL"

        # 중요:
        # 기존처럼 전체 global_points를 보내지 말고,
        # 현재 위치 기준 local segment만 planning_path로 보냄.
        # 그래야 S자 코너에서 다음 코너를 너무 일찍 보고 먼저 회전하지 않음.
        return self.smooth_points(local_points), "GLOBAL"
        # return list(local_points), "GLOBAL"

    def main_loop(self):
        rate = rospy.Rate(self.publish_rate)
        while not rospy.is_shutdown():
            self.global_path_msg.header.stamp = rospy.Time.now()
            self.global_path_pub.publish(self.global_path_msg)

            if not self.has_odom:
                rospy.logwarn_throttle(1.0, "[midterm_local_path] waiting for /odom")
                rate.sleep()
                continue

            current_waypoint = self.find_current_waypoint()
            local_points = self.get_local_points(current_waypoint)
            (
                obstacle_on_path,
                avoidance_trigger,
                return_blocked,
                nearest_dist,
                path_dist,
                active_obstacle,
            ) = self.decide_obstacle_state()

            self.update_mode(
                local_points,
                avoidance_trigger,
                return_blocked,
                active_obstacle,
            )
            planning_points, planning_mode = self.build_planning_points(local_points)

            self.local_path_pub.publish(self.build_path(local_points))
            self.planning_path_pub.publish(self.build_path(planning_points))
            self.planning_mode_pub.publish(String(data=planning_mode))

            if self.enable_log:
                nearest_text = "None" if nearest_dist == float("inf") else "%.2fm" % nearest_dist
                path_text = "None" if path_dist == float("inf") else "%.2fm" % path_dist
                obstacle_s = (
                    "None"
                    if active_obstacle is None
                    else "%.2fm" % active_obstacle["s"]
                )
                obstacle_y = (
                    "None"
                    if active_obstacle is None
                    else "%.2fm" % active_obstacle["lateral"]
                )
                rospy.loginfo_throttle(
                    0.5,
                    "[midterm_local_path] wp=%d planning=%s mode=%s side=%s offset=%.2f "
                    "obstacle=%s trigger=%s blocked=%s obs_x=%s obs_y=%s nearest=%s path=%s",
                    current_waypoint,
                    planning_mode,
                    self.mode,
                    self.selected_side,
                    self.selected_offset if self.mode == "AVOIDING" else self.return_offset,
                    obstacle_on_path,
                    avoidance_trigger,
                    return_blocked,
                    obstacle_s,
                    obstacle_y,
                    nearest_text,
                    path_text,
                )

            rate.sleep()


if __name__ == "__main__":
    try:
        MidtermLocalPathPlanner()
    except rospy.ROSInterruptException:
        pass
