#!/usr/bin/env python3
# -*- coding: utf-8 -*-

import rospy
import numpy as np

from math import sqrt, atan2, sin, cos
from nav_msgs.msg import Path
from geometry_msgs.msg import PoseStamped, PointStamped
from std_msgs.msg import Bool


class AvoidancePathPlanner:
    def __init__(self):
        rospy.init_node("avoidance_path_planner", anonymous=True)

        # -----------------------------
        # Parameters
        # -----------------------------
        self.local_path_topic = rospy.get_param(
            "~local_path_topic",
            "/local_path"
        )

        self.planning_path_topic = rospy.get_param(
            "~planning_path_topic",
            "/planning_path"
        )

        self.obstacle_position_topic = rospy.get_param(
            "~obstacle_position_topic",
            "/obstacle_position_map"
        )

        self.avoidance_trigger_topic = rospy.get_param(
            "~avoidance_trigger_topic",
            "/avoidance_trigger"
        )

        self.return_to_path_topic = rospy.get_param(
            "~return_to_path_topic",
            "/return_to_path"
        )

        self.left_avoid_offset = rospy.get_param(
            "~left_avoid_offset",
            1.1
        )

        self.right_avoid_offset = rospy.get_param(
            "~right_avoid_offset",
            -1.3
        )

        self.transition_distance = rospy.get_param(
            "~transition_distance",
            10.0
        )

        if self.transition_distance <= 0.0:
            rospy.logwarn(
                "[avoidance_path_planner] transition_distance <= 0 감지, 0.1로 강제 조정"
            )
            self.transition_distance = 0.1

        self.collision_check_width = rospy.get_param(
            "~collision_check_width",
            0.9
        )

        self.obstacle_timeout = rospy.get_param(
            "~obstacle_timeout",
            0.5
        )

        self.decision_rate = rospy.get_param(
            "~decision_rate",
            20.0
        )

        self.enable_log = rospy.get_param(
            "~enable_log",
            True
        )

        self.enable_debug_path = rospy.get_param(
            "~enable_debug_path",
            True
        )

        # ★ 진입/복귀 시 오프셋이 시간축으로 급변하지 않도록 하는 rate limiter (m/s)
        #    NORMAL<->AVOIDING 전환 순간 목표 오프셋으로 서서히 접근하게 만듦
        self.offset_rate_limit = rospy.get_param(
            "~offset_rate_limit",
            0.5
        )

        # -----------------------------
        # State variables
        # -----------------------------
        self.local_path = None
        self.is_path = False

        self.avoidance_trigger = False
        self.return_to_path = False

        self.mode = "NORMAL"
        self.selected_offset = 0.0
        self.selected_side = "CENTER"

        # ★ 실제로 매 프레임 적용되는 오프셋 (rate limiter로 서서히 target_offset을 따라감)
        self.current_offset = 0.0

        self.obstacles = []

        # -----------------------------
        # Subscribers
        # -----------------------------
        rospy.Subscriber(
            self.local_path_topic,
            Path,
            self.local_path_callback,
            queue_size=1
        )

        rospy.Subscriber(
            self.avoidance_trigger_topic,
            Bool,
            self.avoidance_trigger_callback,
            queue_size=1
        )

        rospy.Subscriber(
            self.return_to_path_topic,
            Bool,
            self.return_to_path_callback,
            queue_size=1
        )

        rospy.Subscriber(
            self.obstacle_position_topic,
            PointStamped,
            self.obstacle_position_callback,
            queue_size=10
        )

        # -----------------------------
        # Publishers
        # -----------------------------
        self.planning_path_pub = rospy.Publisher(
            self.planning_path_topic,
            Path,
            queue_size=1
        )

        self.left_path_pub = rospy.Publisher(
            "/avoidance_path_left",
            Path,
            queue_size=1
        )

        self.right_path_pub = rospy.Publisher(
            "/avoidance_path_right",
            Path,
            queue_size=1
        )

        rospy.loginfo("[avoidance_path_planner] Started")
        rospy.loginfo("[avoidance_path_planner] local_path_topic: %s", self.local_path_topic)
        rospy.loginfo("[avoidance_path_planner] planning_path_topic: %s", self.planning_path_topic)

        self.main_loop()

    def local_path_callback(self, msg):
        self.local_path = msg
        self.is_path = True

    def avoidance_trigger_callback(self, msg):
        self.avoidance_trigger = msg.data

    def return_to_path_callback(self, msg):
        self.return_to_path = msg.data

    def obstacle_position_callback(self, msg):
        self.obstacles.append({
            "point": msg.point,
            "stamp": rospy.Time.now()
        })

    def remove_old_obstacles(self):
        now = rospy.Time.now()
        valid_obstacles = []

        for obs in self.obstacles:
            age = (now - obs["stamp"]).to_sec()
            if age <= self.obstacle_timeout:
                valid_obstacles.append(obs)

        self.obstacles = valid_obstacles

    def calc_path_length_list(self, path):
        length_list = [0.0]

        for i in range(1, len(path.poses)):
            prev = path.poses[i - 1].pose.position
            curr = path.poses[i].pose.position

            dist = sqrt(
                (curr.x - prev.x) ** 2 +
                (curr.y - prev.y) ** 2
            )

            length_list.append(length_list[-1] + dist)

        return length_list

    def smooth_step(self, s):
        if s <= 0.0:
            return 0.0
        if s >= 1.0:
            return 1.0

        return 3.0 * s * s - 2.0 * s * s * s

    def generate_offset_path(self, ref_path, offset):
        # ★ [치명적 버그 수정 방어코드] 오프셋이 완전히 0일 때는 기하 왜곡 연산을 생략하고 원본 패스를 즉시 반환
        # 주행 중에 슬라이딩 윈도우 형태로 로컬 패스가 갱신되더라도 직진 안정성이 깨지지 않고 똑바로 주행하게 함
        if abs(offset) < 0.001:
            return ref_path

        out_path = Path()
        out_path.header.stamp = rospy.Time.now()
        out_path.header.frame_id = ref_path.header.frame_id

        if len(ref_path.poses) < 2:
            return ref_path

        length_list = self.calc_path_length_list(ref_path)

        for i in range(len(ref_path.poses)):
            pose = ref_path.poses[i].pose.position

            if i < len(ref_path.poses) - 1:
                next_pose = ref_path.poses[i + 1].pose.position
                theta = atan2(next_pose.y - pose.y, next_pose.x - pose.x)
            else:
                prev_pose = ref_path.poses[i - 1].pose.position
                theta = atan2(pose.y - prev_pose.y, pose.x - prev_pose.x)

            ratio = length_list[i] / self.transition_distance
            smooth_ratio = self.smooth_step(ratio)

            curr_offset = offset * smooth_ratio

            normal_x = -sin(theta)
            normal_y = cos(theta)

            new_pose = PoseStamped()
            new_pose.header = out_path.header
            new_pose.pose.position.x = pose.x + curr_offset * normal_x
            new_pose.pose.position.y = pose.y + curr_offset * normal_y
            new_pose.pose.position.z = 0.0
            new_pose.pose.orientation.x = 0.0
            new_pose.pose.orientation.y = 0.0
            new_pose.pose.orientation.z = 0.0
            new_pose.pose.orientation.w = 1.0

            out_path.poses.append(new_pose)

        return out_path

    def calc_min_dist_path_to_obstacles(self, path):
        if len(self.obstacles) == 0:
            return float("inf")

        min_dist = float("inf")

        for obs in self.obstacles:
            ox = obs["point"].x
            oy = obs["point"].y

            for pose in path.poses:
                px = pose.pose.position.x
                py = pose.pose.position.y

                dist = sqrt((px - ox) ** 2 + (py - oy) ** 2)

                if dist < min_dist:
                    min_dist = dist

        return min_dist

    def get_nearest_obstacle_side(self):
        # ★ [버그 수정] 최소 5개 이상의 점이 없을 시 방어 및 계산용 인덱스 확보
        if self.local_path is None or len(self.local_path.poses) < 5:
            return "CENTER"

        if len(self.obstacles) == 0:
            return "CENTER"

        # ★ [방향 노이즈 버그 수정] 0번 and 1번 대신 여유 있게 0번 and 5번 인덱스를 매칭하여 정밀한 진행 방향 theta 유도
        p0 = self.local_path.poses[0].pose.position
        p5 = self.local_path.poses[5].pose.position

        theta = atan2(p5.y - p0.y, p5.x - p0.x)

        nearest_obs = None
        nearest_dist = float("inf")

        for obs in self.obstacles:
            ox = obs["point"].x
            oy = obs["point"].y

            dist = sqrt((ox - p0.x) ** 2 + (oy - p0.y) ** 2)

            if dist < nearest_dist:
                nearest_dist = dist
                nearest_obs = obs

        if nearest_obs is None:
            return "CENTER"

        ox = nearest_obs["point"].x
        oy = nearest_obs["point"].y

        dx = ox - p0.x
        dy = oy - p0.y

        local_y = -sin(theta) * dx + cos(theta) * dy

        if local_y > 0.2:
            return "LEFT"
        elif local_y < -0.2:
            return "RIGHT"
        else:
            return "CENTER"

    def select_avoidance_path(self):
        left_path = self.generate_offset_path(
            self.local_path,
            self.left_avoid_offset
        )

        right_path = self.generate_offset_path(
            self.local_path,
            self.right_avoid_offset
        )

        if self.enable_debug_path:
            self.left_path_pub.publish(left_path)
            self.right_path_pub.publish(right_path)

        left_min_dist = self.calc_min_dist_path_to_obstacles(left_path)
        right_min_dist = self.calc_min_dist_path_to_obstacles(right_path)

        obstacle_side = self.get_nearest_obstacle_side()

        if obstacle_side == "LEFT":
            preferred_side = "RIGHT"
        elif obstacle_side == "RIGHT":
            preferred_side = "LEFT"
        else:
            preferred_side = "LEFT"

        left_safe = left_min_dist > self.collision_check_width
        right_safe = right_min_dist > self.collision_check_width

        if preferred_side == "LEFT":
            if left_safe:
                return self.left_avoid_offset, "LEFT"
            elif right_safe:
                return self.right_avoid_offset, "RIGHT"
            else:
                if left_min_dist >= right_min_dist:
                    return self.left_avoid_offset, "LEFT"
                else:
                    return self.right_avoid_offset, "RIGHT"
        else:
            if right_safe:
                return self.right_avoid_offset, "RIGHT"
            elif left_safe:
                return self.left_avoid_offset, "LEFT"
            else:
                if right_min_dist >= left_min_dist:
                    return self.right_avoid_offset, "RIGHT"
                else:
                    return self.left_avoid_offset, "LEFT"

    def update_mode_and_publish(self):
        self.remove_old_obstacles()

        if not self.is_path or self.local_path is None:
            return

        # ---- 모드 전환 판정 (목표값만 결정, 실제 적용은 rate limiter가 담당) ----
        if self.mode == "NORMAL":
            if self.avoidance_trigger:
                offset, side = self.select_avoidance_path()
                self.mode = "AVOIDING"
                self.selected_offset = offset
                self.selected_side = side

        elif self.mode == "AVOIDING":
            if self.return_to_path:
                self.mode = "NORMAL"
                self.selected_offset = 0.0
                self.selected_side = "CENTER"

        target_offset = self.selected_offset if self.mode == "AVOIDING" else 0.0

        # ★ 시간 축 rate limiter: current_offset이 target_offset으로 한 번에 안 튀고
        #    프레임마다 최대 (offset_rate_limit / decision_rate)만큼만 접근하게 함
        max_step = self.offset_rate_limit / self.decision_rate
        delta = target_offset - self.current_offset

        if abs(delta) <= max_step:
            self.current_offset = target_offset
        else:
            self.current_offset += max_step if delta > 0 else -max_step

        # ★ NORMAL/AVOIDING 구분 없이 항상 같은 함수로 경로 생성 -> 진입/복귀 대칭적으로 처리
        publish_path = self.generate_offset_path(self.local_path, self.current_offset)
        self.planning_path_pub.publish(publish_path)

        if self.enable_log:
            # ★ [요청 반영] 앞 3개만 찍던 것 -> 확정되어 실제로 퍼블리시된 경로 포인트 전체를 다 찍도록 변경
            #    장애물 없을 때 local_path 그대로 나가는지 / offset 적용이 경로 끝까지 제대로 반영되는지
            #    전체 좌표로 직접 눈으로 확인하기 위함
            path_coords_str = "경로 데이터 없음"
            total_pts = 0

            if publish_path and len(publish_path.poses) > 0:
                total_pts = len(publish_path.poses)
                all_pts = publish_path.poses
                path_coords_str = "".join([f"\n  -> Pt {idx+1}: X: {p.pose.position.x:.2f}, Y: {p.pose.position.y:.2f}" for idx, p in enumerate(all_pts)])

            # ★ [요청 사항 반영] True/False 출력을 직관적인 ON / OFF 문자로 치환
            trigger_status = "ON" if self.avoidance_trigger else "OFF"
            return_status = "ON" if self.return_to_path else "OFF"

            rospy.loginfo_throttle(
                0.5,
                "\n========== Avoidance Path Planner ==========\n"
                f"mode              : {self.mode}\n"
                f"avoidance_trigger : {trigger_status}\n"
                f"return_to_path    : {return_status}\n"
                f"selected_side     : {self.selected_side}\n"
                f"target_offset     : {target_offset:.2f} m\n"
                f"current_offset    : {self.current_offset:.2f} m\n"
                f"obstacles_alive   : {len(self.obstacles)}\n"
                f"[Avoidance Path] 총 포인트 수: {total_pts}개{path_coords_str}\n"
                "=========================================="
            )

    def main_loop(self):
        rate = rospy.Rate(self.decision_rate)

        while not rospy.is_shutdown():
            self.update_mode_and_publish()
            rate.sleep()


if __name__ == "__main__":
    try:
        AvoidancePathPlanner()
    except rospy.ROSInterruptException:
        pass
