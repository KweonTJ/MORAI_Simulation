#!/usr/bin/env python3
# -*- coding: utf-8 -*-

import rospy
import rospkg
import os
from math import cos, sin, sqrt, pow, atan2
from geometry_msgs.msg import Point, PoseStamped
from nav_msgs.msg import Odometry, Path
from morai_msgs.msg import CtrlCmd
from std_msgs.msg import Int32
import numpy as np
from tf.transformations import euler_from_quaternion

# 🔧 YOLO 및 대회 규정 설정
YOLO_TOPIC = "/yolo_detections"
GO_SIGNAL_IDS = [3]                 
SIGN_NAMES = {1: "RED(빨강)", 2: "YELLOW(노랑)", 3: "STRAIGHT_LEFT(직좌)"}

# 🔧 [규정 반영] 도착 구역 중심 좌표 및 완주 기준 세팅 [cite: 8, 22]
TARGET_PARKING_X = 125.42
TARGET_PARKING_Y = -85.00
PARKING_TOLERANCE = 0.25 # 반경 0.3m 이내 감점 없음을 달성하기 위해 0.25m로 타이트하게 설정

class pure_pursuit:
    def __init__(self):
        rospy.init_node('pure_pursuit', anonymous=True)

        rospy.Subscriber("odom", Odometry, self.odom_callback)
        rospy.Subscriber(YOLO_TOPIC, Int32, self.yolo_callback)
        self.ctrl_cmd_pub = rospy.Publisher('ctrl_cmd_0', CtrlCmd, queue_size=1)

        self.ctrl_cmd_msg = CtrlCmd()
        self.ctrl_cmd_msg.longlCmdType = 1

        self.is_odom = False
        self.is_path = False
        self.is_go_signal = False
        self.is_finished = False # 완주(주차) 상태 플래그
        self.current_sign_id = -1

        self.forward_point = Point()
        self.current_postion = Point()
        self.current_velocity_kph = 0.0

        # 🔧 [수정] WeGo_ERP42의 실제 휠베이스 반영 
        self.vehicle_length = 1.04 
        self.lfd = 8.0

        self.min_lfd = 3.0
        self.start_min_lfd = 6.5
        # 🔧 [수정] 인덱스 기준이므로 넉넉하게 약 3~5m 주행할 때까지 start_min_lfd 유지하도록 40으로 증가
        self.start_guard_dist = 40 

        self.max_lfd = 30.0
        self.lfd_gain = 0.78
        # 🔧 [수정] 20km/h 초과 감점을 피하기 위해 목표 속도 하향 조정 [cite: 53, 79]
        self.target_velocity = 19.5 

        self.pid = pidControl()
        self.global_path = Path()

        try:
            full_path = '/home/a/catkin_ws/src/beginner_tutorials_answer/path/path.txt'

            with open(full_path, 'r') as f:
                lines = f.readlines()
                for line in lines:
                    tmp = line.split()
                    if len(tmp) < 2:
                        continue
                    pose = PoseStamped()
                    pose.pose.position.x = float(tmp[0])
                    pose.pose.position.y = float(tmp[1])
                    pose.pose.position.z = float(tmp[2]) if len(tmp) >= 3 else 0.0
                    self.global_path.poses.append(pose)

            self.is_path = True
            print("\n✅ 텍스트 경로 로드 성공!\n")

        except Exception as e:
            rospy.logerr(f"\n❌ 경로 로드 중 에러 발생: {e}\n")

        if self.is_path:
            self.vel_planning = velocityPlanning(self.target_velocity / 3.6, 0.15)
            self.velocity_list = self.vel_planning.curvedBaseVelocity(self.global_path, 15)

        rate = rospy.Rate(30)
        while not rospy.is_shutdown():
            if self.is_path and self.is_odom:
                
                # 🔧 [규정 반영] 완주 및 주차 미션 거리 체크 [cite: 7, 8, 22]
                dist_to_park = sqrt(pow(self.current_postion.x - TARGET_PARKING_X, 2) + 
                                    pow(self.current_postion.y - TARGET_PARKING_Y, 2))
                
                # 목적지 0.25m 이내 진입 시 완벽하게 제동 유지
                if dist_to_park <= PARKING_TOLERANCE or self.is_finished:
                    self.is_finished = True
                    self.ctrl_cmd_msg.steering = 0.0
                    self.ctrl_cmd_msg.accel = 0.0
                    self.ctrl_cmd_msg.brake = 1.0
                    print(f"🏁 주차 완료! 도착 구역과의 오차: {dist_to_park:.3f}m (감점 없음!)")
                    self.ctrl_cmd_pub.publish(self.ctrl_cmd_msg)
                    rate.sleep()
                    continue

                # 신호 대기 로직
                if not self.is_go_signal:
                    self.ctrl_cmd_msg.steering = 0.0
                    self.ctrl_cmd_msg.accel = 0.0
                    self.ctrl_cmd_msg.brake = 1.0
                    self.ctrl_cmd_pub.publish(self.ctrl_cmd_msg)
                    sign_txt = SIGN_NAMES.get(self.current_sign_id, f"ID={self.current_sign_id}")
                    print(f"[SIGNAL WAIT] 직좌 신호 대기 중... (현재 신호: {sign_txt}) → 정지")
                    rate.sleep()
                    continue

                self.current_waypoint = self.get_current_waypoint(self.global_path)
                total_waypoints = len(self.global_path.poses)

                if self.current_waypoint >= len(self.velocity_list) - 1:
                    self.target_velocity = 0.0
                else:
                    self.target_velocity = self.velocity_list[self.current_waypoint] * 3.6

                # 조향각 계산
                steering = self.calc_pure_pursuit()

                if self.is_look_forward_point:
                    self.ctrl_cmd_msg.steering = steering
                    output = self.pid.pid(self.target_velocity, self.current_velocity_kph)

                    if output > 0.0:
                        self.ctrl_cmd_msg.accel = min(output, 1.0)
                        self.ctrl_cmd_msg.brake = 0.0
                    else:
                        self.ctrl_cmd_msg.accel = 0.0
                        self.ctrl_cmd_msg.brake = min(-output, 1.0)
                else:
                    self.ctrl_cmd_msg.steering = 0.0
                    self.ctrl_cmd_msg.accel = 0.0
                    self.ctrl_cmd_msg.brake = 1.0

                print(f"[RUNNING] Target: {self.target_velocity:.1f}km/h | Current: {self.current_velocity_kph:.1f}km/h | "
                      f"lfd: {self.lfd:.1f}m | 남은거리: {dist_to_park:.1f}m")
                self.ctrl_cmd_pub.publish(self.ctrl_cmd_msg)

            rate.sleep()

    def yolo_callback(self, msg):
        self.current_sign_id = msg.data
        if not self.is_go_signal and self.current_sign_id in GO_SIGNAL_IDS:
            self.is_go_signal = True
            print(f"\n🟢 직좌 신호 인식! (Class ID: {self.current_sign_id}) → 경로 추종 주행 시작\n")

    def odom_callback(self, msg):
        self.is_odom = True
        self.current_postion.x = msg.pose.pose.position.x
        self.current_postion.y = msg.pose.pose.position.y

        odom_quaternion = (msg.pose.pose.orientation.x, msg.pose.pose.orientation.y,
                           msg.pose.pose.orientation.z, msg.pose.pose.orientation.w)
        _, _, self.vehicle_yaw = euler_from_quaternion(odom_quaternion)

        vx = msg.twist.twist.linear.x
        vy = msg.twist.twist.linear.y
        self.current_velocity_kph = sqrt(vx**2 + vy**2) * 3.6

    def get_current_waypoint(self, global_path):
        min_dist = float('inf')
        current_waypoint = -1

        if hasattr(self, 'prev_waypoint'):
            start_idx = max(0, self.prev_waypoint - 20)
            end_idx = min(len(global_path.poses), self.prev_waypoint + 80)
        else:
            start_idx = 0
            end_idx = len(global_path.poses)

        for i in range(start_idx, end_idx):
            dx = self.current_postion.x - global_path.poses[i].pose.position.x
            dy = self.current_postion.y - global_path.poses[i].pose.position.y
            dist = sqrt(pow(dx, 2) + pow(dy, 2))
            if min_dist > dist:
                min_dist = dist
                current_waypoint = i

        self.prev_waypoint = current_waypoint
        return current_waypoint

    def calc_pure_pursuit(self):
        current_vel_mps = self.current_velocity_kph / 3.6
        self.lfd = current_vel_mps * self.lfd_gain

        idx = self.current_waypoint if hasattr(self, 'current_waypoint') and self.current_waypoint != -1 else 0
        if idx < int(self.start_guard_dist):
            effective_min_lfd = self.start_min_lfd
        else:
            effective_min_lfd = self.min_lfd

        if self.lfd < effective_min_lfd:
            self.lfd = effective_min_lfd
        elif self.lfd > self.max_lfd:
            self.lfd = self.max_lfd

        vehicle_position = self.current_postion
        self.is_look_forward_point = False

        translation = [vehicle_position.x, vehicle_position.y]

        trans_matrix = np.array([
            [cos(self.vehicle_yaw), -sin(self.vehicle_yaw), translation[0]],
            [sin(self.vehicle_yaw),  cos(self.vehicle_yaw), translation[1]],
            [0,                      0,                      1]])

        det_trans_matrix = np.linalg.inv(trans_matrix)

        start_idx = self.current_waypoint if hasattr(self, 'current_waypoint') and self.current_waypoint != -1 else 0

        for i in range(start_idx, len(self.global_path.poses)):
            path_point = self.global_path.poses[i].pose.position
            global_path_point = [path_point.x, path_point.y, 1]
            local_path_point = det_trans_matrix.dot(global_path_point)

            if local_path_point[0] > 0:
                dis = sqrt(pow(local_path_point[0], 2) + pow(local_path_point[1], 2))
                if dis >= self.lfd:
                    self.forward_point = path_point
                    self.is_look_forward_point = True
                    break

        if self.is_look_forward_point:
            theta = atan2(local_path_point[1], local_path_point[0])
            dis = sqrt(pow(self.forward_point.x - vehicle_position.x, 2) +
                       pow(self.forward_point.y - vehicle_position.y, 2))
            if dis < 1.0:
                dis = 1.0

            steering = atan2((2 * self.vehicle_length * sin(theta)), dis)
            
            # 🔧 [수정] WeGo_ERP42 최대 조향각 클램핑 (약 28도 = 0.489 rad)
            max_steering = 0.489
            steering = max(min(steering, max_steering), -max_steering)
            
        else:
            steering = 0.0

        return steering


class pidControl:
    def __init__(self):
        self.p_gain = 0.5
        self.i_gain = 0.00
        self.d_gain = 0.03
        self.prev_error = 0
        self.i_control = 0
        self.controlTime = 0.02

    def pid(self, target_vel, current_vel):
        error = target_vel - current_vel
        p_control = self.p_gain * error
        self.i_control += self.i_gain * error * self.controlTime
        d_control = self.d_gain * (error - self.prev_error) / self.controlTime
        output = p_control + self.i_control + d_control
        self.prev_error = error
        return output


class velocityPlanning:
    def __init__(self, car_max_speed, road_friction):
        self.car_max_speed = car_max_speed
        self.road_friction = road_friction

    def curvedBaseVelocity(self, global_path, point_num):
        out_vel_plan = []
        path_len = len(global_path.poses)

        if path_len < point_num * 2:
            return [self.car_max_speed] * path_len

        for i in range(0, point_num):
            out_vel_plan.append(self.car_max_speed)

        for i in range(point_num, path_len - point_num):
            x_list = []
            y_list = []
            for box in range(-point_num, point_num):
                x = global_path.poses[i + box].pose.position.x
                y = global_path.poses[i + box].pose.position.y
                x_list.append([-2 * x, -2 * y, 1])
                y_list.append((-x * x) - (y * y))

            x_matrix = np.array(x_list)
            y_matrix = np.array(y_list)
            x_trans = x_matrix.T

            try:
                a_matrix = np.linalg.inv(x_trans.dot(x_matrix)).dot(x_trans).dot(y_matrix)
                a = a_matrix[0]
                b = a_matrix[1]
                c = a_matrix[2]
                r = sqrt(a * a + b * b - c)
                v_max = sqrt(r * 9.8 * self.road_friction)

                if v_max > self.car_max_speed:
                    v_max = self.car_max_speed
            except:
                v_max = self.car_max_speed

            out_vel_plan.append(v_max)

        for i in range(path_len - point_num, path_len - 10):
            out_vel_plan.append(10.0 / 3.6)

        for i in range(path_len - 10, path_len):
            out_vel_plan.append(0.0)

        return out_vel_plan


if __name__ == '__main__':
    try:
        test_track = pure_pursuit()
    except rospy.ROSInterruptException:
        pass
