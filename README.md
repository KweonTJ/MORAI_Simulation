# MORAI_Simulation
## 대회 개요
- 자율주행 PG응용 중간 프로젝트
- MORAI 시뮬레이션 환경에서 ERP - 42 차량을 이용해서 C-track 완주
- 완주 기준은 차량 중심이 도착 구역 중심으로부터 반경 1.5m 이내에 정지하면 완주
## 주행 규칙
- 도로교통법 준수 (역주행 금지, 차선 내 주행)
- 중앙선 침범은 장애물 회피, 공지도니 경로 상 불가피한 경우에만 허용, 해당 구간 통과 후 원래 차선 복귀
- 속도 : 최대 20km/h 이하
- 코드 실행 : 신호등이 빨간불인 상태에서 조교가 실행 -> 초록불 전환시 출발
## 주행 로직
- GPS/IMU 기반 위치 추정
- 경로 생성 및 발행
- Pure Pursuit 조향
- PID 속도 제어
- YOLO 신호등 출발 조건
- LiDAR 장애물 인식
- ---
## 코드 설명
- **위치 추정** : gpsimu_parser.py
	- /gps, /imu 구독 및 /odom 발행
- **경로 생성** : path_maker.py
	- /odom을 받아 차량 위치를 텍스트 파일로 저장
- **전역 경로 발행** : global_path_pub.py
	- path.txt를 읽어 /global_path로 30Hz 발행
- **지역 경로 생성** : local_path_pub.py
	- /odom, /global_path 구독. 현재 차량 위치와 가장 가까운 waypoint를 찾고 609개의 waypoint를 잘라 /local_path로 publish
- **신호등 인식** : yolo_detection.py
- **Pure Pursuit 조향 로직**
	- 현재 차량 속도를 기준으로 lfd 계산 (최소 5m, 최대 30m)
	- 전역 경로 점들을 차량 기준  local 좌표계로 변환
	- 차량 앞쪽에 있으면서 lfd 이상인 첫 번째 점을 전방 주시점으로 선택
	- 선택한 점의 각도 theta를 이용해 조향각 계산
- **속도 제어** : PID + 곡률 기반 속도 계획
	- PID 계수 : P = 0.5, I = 0.00 D = 0.03
	- 최대 속도 계산 : $v_{max}=\sqrt{r*9.8*road_{friction}}$
- **LiDAR 장애물 인식** : lidar_clustering.py
	- 클러스터가 bbox 필터를 통과하면 중심점을 `/cluster_positions`로 publish, 다중 프레임에서 일정 횟수 이상 반복 감지된 장애물은 /confirmed_obstacle_positions로 publish
## 코드 실행
- ROS Bridge 실행
```
roslaunch rosbridge_server rosbridge_websocket.launch
```
- GPS, IMU 센서 네트워크 연결
```
rosrun beginner_tutorials gpsimu_parser.py
```
- launch 전체 노드 실행
```
roslaunch <package><launch file>.launch
```
