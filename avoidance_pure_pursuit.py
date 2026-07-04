#!/usr/bin/env python3
# -*- coding: utf-8 -*-

import rospy
import numpy as np
from math import sqrt, atan2, sin, cos, pi
from nav_msgs.msg import Path
from geometry_msgs.msg import PoseStamped
from morai_msgs.msg import CtrlCmd, EgoVehicleStatus

class PurePursuit:
    def __init__(self):
        rospy.init_node("pure_pursuit", anonymous=True)

        # -----------------------------
        # Parameters
        # -----------------------------
        self.path_topic = rospy.get_param("~path_topic", "/planning_path")
        self.cmd_topic = rospy.get_param("~cmd_topic", "/ctrl_cmd")
        self.status_topic = rospy.get_param("~status_topic", "/Ego_topic")

        self.wheel_base = rospy.get_param("~wheel_base", 2.7)
        self.k_lfd = rospy.get_param("~k_lfd", 1.0)          # 속도 비례 Lfd 계수
        self.min_lfd = rospy.get_param("~min_lfd", 3.0)      # 최소 Lfd (m)
        self.max_lfd = rospy.get_param("~max_lfd", 30.0)     # 최대 Lfd (m)
        self.target_v = rospy.get_param("~target_v", 40.0)   # 목표 속도 (km/h)

        # -----------------------------
        # Variables
        # -----------------------------
        self.path = None
        self.is_path = False
        self.current_v = 0.0  # 단위: m/s (기존 버그 수정: km/h로 환산하지 않고 m/s 순수 값 유지)
        self.current_v_kmh = 0.0 # 모니터링용 km/h

        self.ego_x = 0.0
        self.ego_y = 0.0
        self.ego_yaw = 0.0

        # -----------------------------
        # Subscribers & Publishers
        # -----------------------------
        rospy.Subscriber(self.path_topic, Path, self.path_callback, queue_size=1)
        rospy.Subscriber(self.status_topic, EgoVehicleStatus, self.status_callback, queue_size=1)
        self.cmd_pub = rospy.Publisher(self.cmd_topic, CtrlCmd, queue_size=1)

        rospy.loginfo("[pure_pursuit] Started")
        self.main_loop()

    def path_callback(self, msg):
        self.path = msg
        self.is_path = True

    def status_callback(self, msg):
        # ★ 버그 수정 핵심: msg.velocity는 Vector3 타입이므로 스칼라 속력값으로 계산해야 합니다.
        # 차량의 x축, y축 속도 성분을 이용하여 선속도 크기(m/s)를 유도합니다.
        vx = msg.velocity.x
        vy = msg.velocity.y
        
        self.current_v = sqrt(vx*vx + vy*vy)
        self.current_v_kmh = self.current_v * 3.6  # 디버깅/로그용 환산

        self.ego_x = msg.position.x
        self.ego_y = msg.position.y
        
        # 쿼터니언 -> Yaw 변환
        qx = msg.orientation.x
        qy = msg.orientation.y
        qz = msg.orientation.z
        qw = msg.orientation.w
        siny_cosp = 2 * (qw * qz + qx * qy)
        cosy_cosp = 1 - 2 * (qy * qy + qz * qz)
        self.ego_yaw = atan2(siny_cosp, cosy_cosp)

    def main_loop(self):
        rate = rospy.Rate(50)  # 50Hz 제어 루프

        while not rospy.is_shutdown():
            cmd = CtrlCmd()
            
            # ★ 에러 수정: 하위 버전 morai_msgs와의 호환성을 위해 longCmdType 속성 제거
            # 구버전 메시지 형식에서는 속도와 조향각만 넣어주면 시뮬레이터가 자동으로 속도 제어를 수행합니다.

            if not self.is_path or self.path is None or len(self.path.poses) == 0:
                # 경로가 없으면 정지 명령
                cmd.velocity = 0.0
                cmd.steering = 0.0
                self.cmd_pub.publish(cmd)
                rate.sleep()
                continue

            # 1. 가변 Lfd 계산 (m/s 단위를 기반으로 하여 오버슈트 방지)
            lfd = self.k_lfd * self.current_v
            if lfd < self.min_lfd:
                lfd = self.min_lfd
            elif lfd > self.max_lfd:
                lfd = self.max_lfd

            # 2. Look-ahead Point (전방 주시점) 찾기
            target_idx = -1
            for i, pose in enumerate(self.path.poses):
                dx = pose.pose.position.x - self.ego_x
                dy = pose.pose.position.y - self.ego_y
                dist = sqrt(dx*dx + dy*dy)

                if dist >= lfd:
                    target_idx = i
                    break

            # 끝까지 가도 Lfd를 만족하는 점이 없으면 마지막 점 선택
            if target_idx == -1:
                target_idx = len(self.path.poses) - 1

            target_pose = self.path.poses[target_idx].pose.position

            # 3. 차량 좌표계 기준 상대 목표 좌표 계산
            dx = target_pose.x - self.ego_x
            dy = target_pose.y - self.ego_y

            # 로테이션 행렬 역변환 (Global -> Local)
            local_x = cos(self.ego_yaw) * dx + sin(self.ego_yaw) * dy
            local_y = -sin(self.ego_yaw) * dx + cos(self.ego_yaw) * dy

            # 4. Pure Pursuit 기하학 기반 조향각(Steering Angle) 계산
            # delta = atan2(2 * WheelBase * sin(alpha), Lfd)
            # 차량 좌표계 기준이므로 sin(alpha) = local_y / Lfd 가 성립함
            alpha = atan2(local_y, local_x)
            steering_angle = atan2(2.0 * self.wheel_base * sin(alpha), lfd)

            # 조향 범위 제한 (-30도 ~ +30도 대략적인 안전 장치 라디안 변환)
            max_steer = 30.0 * pi / 180.0
            steering_angle = np.clip(steering_angle, -max_steer, max_steer)

            # 5. 명령 퍼블리시 (MoraI CC 모드 속도 입력 요구사항: km/h)
            cmd.velocity = self.target_v
            cmd.steering = steering_angle
            self.cmd_pub.publish(cmd)

            rospy.loginfo_throttle(1.0, f"[PurePursuit] V: {self.current_v_kmh:.1f} km/h | Lfd: {lfd:.2f} m | Steer: {steering_angle * 180.0 / pi:.1f} deg")

            rate.sleep()

if __name__ == "__main__":
    try:
        PurePursuit()
    except rospy.ROSInterruptException:
        pass
