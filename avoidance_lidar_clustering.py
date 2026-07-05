#!/usr/bin/env python3

import rospy
import numpy as np
from sensor_msgs.msg import PointCloud2, PointField
import sensor_msgs.point_cloud2 as pc2
from visualization_msgs.msg import Marker, MarkerArray
from geometry_msgs.msg import PointStamped
from sklearn.linear_model import RANSACRegressor
import hdbscan
import std_msgs.msg


def get_ros_params():
    params = {
        "ransac_threshold": rospy.get_param("~ransac_threshold", 0.3),
        "min_cluster_size": rospy.get_param("~min_cluster_size", 5),
        "min_samples": rospy.get_param("~min_samples", 3),
        "cluster_selection_epsilon": rospy.get_param("~cluster_selection_epsilon", 1.5),
        "lidar_topic": rospy.get_param("~lidar_topic", "/velodyne_points"),

        "roi_x_min": rospy.get_param("~roi_x_min", -15.0),
        "roi_x_max": rospy.get_param("~roi_x_max", 15.0),
        "roi_y_min": rospy.get_param("~roi_y_min", -6.0),
        "roi_y_max": rospy.get_param("~roi_y_max", 6.0),
        "roi_z_min": rospy.get_param("~roi_z_min", -5.0),
        "roi_z_max": rospy.get_param("~roi_z_max", 5.0),

        # ---- Bounding Box 크기 필터 ----
        "bbox_z_min": rospy.get_param("~bbox_z_min", 0.7),
        "bbox_z_max": rospy.get_param("~bbox_z_max", 2.0),
        "bbox_x_max": rospy.get_param("~bbox_x_max", 5.0),
        "bbox_y_max": rospy.get_param("~bbox_y_max", 2.5),

        # ---- 다중 프레임 트래킹 관련 파라미터 ----
        "track_match_dist": rospy.get_param("~track_match_dist", 0.6),
        "track_confirm_count": rospy.get_param("~track_confirm_count", 8),
        "track_max_miss": rospy.get_param("~track_max_miss", 5),

        "voxel_size": rospy.get_param("~voxel_size", 0.02),
        "enable_rviz_markers": rospy.get_param("~enable_rviz_markers", True),
    }

    rospy.loginfo("[lidar_clustering_node] Parameters loaded successfully.")
    return params


prev_marker_ids = set()
confirmed_prev_marker_ids = set()

# ---- 트랙 관리용 전역 상태 ----
tracks = {}
next_track_id = 0


# PointCloud2 → numpy 고속 변환
def pointcloud_to_xyz(msg):
    try:
        offsets = {f.name: (f.offset, f.datatype) for f in msg.fields}
        n_points = msg.width * msg.height

        standard_layout = (
            n_points > 0 and
            msg.point_step % 4 == 0 and
            len(msg.data) >= n_points * msg.point_step and
            offsets.get("x") == (0, PointField.FLOAT32) and
            offsets.get("y") == (4, PointField.FLOAT32) and
            offsets.get("z") == (8, PointField.FLOAT32)
        )

        if standard_layout:
            floats_per_point = msg.point_step // 4
            data = np.frombuffer(
                msg.data[:n_points * msg.point_step],
                dtype=np.float32
            ).reshape(n_points, floats_per_point)

            points = data[:, 0:3]
            finite_mask = np.isfinite(points).all(axis=1)
            return np.ascontiguousarray(points[finite_mask], dtype=np.float64)
    except Exception:
        pass

    return np.array([
        [p[0], p[1], p[2]]
        for p in pc2.read_points(
            msg,
            field_names=("x", "y", "z"),
            skip_nans=True
        )
    ])


# Voxel 기반 다운샘플링
def voxel_downsample(points, voxel_size=0.02):
    discrete = np.floor(points / voxel_size)
    _, idx = np.unique(discrete, axis=0, return_index=True)
    return points[idx]


# RANSAC으로 지면 제거
def remove_ground_ransac(points, threshold=0.3):
    X = points[:, :2]
    y = points[:, 2]
    ransac = RANSACRegressor(residual_threshold=threshold)

    try:
        ransac.fit(X, y)
        z_pred = ransac.predict(X)
        residuals = np.abs(y - z_pred)
        mask = residuals > threshold
        return points[mask]
    except Exception:
        return points


# 크기가 임계값 이상/이하인 클러스터 제거
def filter_by_bounding_box(
    cluster_points,
    max_length=5.0,
    max_width=2.5,
    min_height=0.7,
    max_height=2.0
):
    x_len = np.ptp(cluster_points[:, 0])
    y_len = np.ptp(cluster_points[:, 1])
    z_len = np.ptp(cluster_points[:, 2])

    return (
        x_len < max_length and
        y_len < max_width and
        min_height <= z_len <= max_height
    )


# 다운샘플링 + 지면 제거 후 포인트 퍼블리시
def publish_downsampled_points(points, frame_id):
    header = std_msgs.msg.Header()
    header.stamp = rospy.Time.now()
    header.frame_id = frame_id
    cloud_msg = pc2.create_cloud_xyz32(header, points)
    downsample_pub.publish(cloud_msg)


# 가까운 클러스터 병합
def merge_close_clusters(points, labels, max_gap=0.5):
    unique_labels = set(labels)
    unique_labels.discard(-1)

    centroids = {}
    for label in unique_labels:
        cluster_points = points[labels == label]
        centroids[label] = np.mean(cluster_points, axis=0)

    merged_labels = {}
    merged = set()

    for label_1 in unique_labels:
        if label_1 in merged:
            continue

        merged_labels[label_1] = label_1

        for label_2 in unique_labels:
            if label_1 == label_2 or label_2 in merged:
                continue

            dist = np.linalg.norm(
                centroids[label_1][:2] - centroids[label_2][:2]
            )

            if dist < max_gap:
                merged_labels[label_2] = label_1
                merged.add(label_2)

    new_labels = np.array([
        merged_labels.get(label, -1) if label != -1 else -1
        for label in labels
    ])

    return new_labels


# ---- 다중 프레임 트래킹 ----
def update_tracks(curr_centroids, match_dist, confirm_count, max_miss):
    global tracks, next_track_id

    unmatched_curr = list(range(len(curr_centroids)))
    matched_track_ids = set()

    # 기존 트랙과 현재 프레임의 centroid를 거리 기준으로 매칭
    for track_id, track in list(tracks.items()):
        if not unmatched_curr:
            break

        best_idx = None
        best_dist = match_dist

        for idx in unmatched_curr:
            dist = np.linalg.norm(
                np.array(curr_centroids[idx][:2]) -
                np.array(track["centroid"][:2])
            )

            if dist < best_dist:
                best_dist = dist
                best_idx = idx

        if best_idx is not None:
            track["centroid"] = curr_centroids[best_idx]
            track["hit_count"] += 1
            track["miss_count"] = 0
            matched_track_ids.add(track_id)
            unmatched_curr.remove(best_idx)

    # 이번 프레임에서 매칭되지 않은 기존 트랙은 miss 증가
    dead_tracks = []
    for track_id, track in tracks.items():
        if track_id not in matched_track_ids:
            track["miss_count"] += 1
            if track["miss_count"] > max_miss:
                dead_tracks.append(track_id)

    # miss_count가 max_miss를 넘은 트랙 삭제
    for track_id in dead_tracks:
        del tracks[track_id]

    # 새로 잡힌 centroid는 새 트랙으로 등록
    for idx in unmatched_curr:
        tracks[next_track_id] = {
            "centroid": curr_centroids[idx],
            "hit_count": 1,
            "miss_count": 0,
        }
        next_track_id += 1

    # hit_count가 confirm_count 이상인 트랙만 확정 장애물
    confirmed_tracks = []
    for track_id, track in tracks.items():
        if track["hit_count"] >= confirm_count:
            confirmed_tracks.append({
                "track_id": track_id,
                "centroid": track["centroid"],
                "hit_count": track["hit_count"],
                "miss_count": track["miss_count"],
            })

    return confirmed_tracks


def publish_delete_markers(marker_array, frame_id, namespace, removed_ids):
    for rem_id in removed_ids:
        del_marker = Marker()
        del_marker.header.frame_id = frame_id
        del_marker.header.stamp = rospy.Time.now()
        del_marker.ns = namespace
        del_marker.id = rem_id
        del_marker.action = Marker.DELETE
        marker_array.markers.append(del_marker)


def publish_empty_markers(frame_id):
    global prev_marker_ids, confirmed_prev_marker_ids

    if not params["enable_rviz_markers"]:
        prev_marker_ids = set()
        confirmed_prev_marker_ids = set()
        return

    marker_array = MarkerArray()
    confirmed_marker_array = MarkerArray()

    publish_delete_markers(marker_array, frame_id, "lidar_clusters", prev_marker_ids)
    publish_delete_markers(confirmed_marker_array, frame_id, "confirmed_obstacles", confirmed_prev_marker_ids)

    marker_pub.publish(marker_array)
    confirmed_marker_pub.publish(confirmed_marker_array)

    prev_marker_ids = set()
    confirmed_prev_marker_ids = set()


def handle_empty_result(frame_id):
    update_tracks(
        [],
        match_dist=params["track_match_dist"],
        confirm_count=params["track_confirm_count"],
        max_miss=params["track_max_miss"],
    )
    publish_empty_markers(frame_id)


# PointCloud 콜백 함수
def pointcloud_callback(msg):
    global prev_marker_ids, confirmed_prev_marker_ids

    frame_id = msg.header.frame_id

    # 고속 변환 함수로 입력 데이터 파싱
    points = pointcloud_to_xyz(msg)

    if len(points) == 0:
        handle_empty_result(frame_id)
        return

    # ROI 필터링
    x_cond = (params["roi_x_min"] <= points[:, 0]) & (points[:, 0] <= params["roi_x_max"])
    y_cond = (params["roi_y_min"] <= points[:, 1]) & (points[:, 1] <= params["roi_y_max"])
    z_cond = (params["roi_z_min"] <= points[:, 2]) & (points[:, 2] <= params["roi_z_max"])

    roi_points = points[x_cond & y_cond & z_cond]

    if len(roi_points) == 0:
        handle_empty_result(frame_id)
        return

    # 다운샘플링
    downsampled_points = voxel_downsample(
        roi_points,
        voxel_size=params["voxel_size"]
    )

    if len(downsampled_points) == 0:
        handle_empty_result(frame_id)
        return

    # 지면 제거
    non_ground_points = remove_ground_ransac(
        downsampled_points,
        threshold=params["ransac_threshold"]
    )

    if len(non_ground_points) == 0:
        handle_empty_result(frame_id)
        return

    # RViz에서 지면 제거 후 포인트 확인용 토픽 발행
    publish_downsampled_points(non_ground_points, frame_id)

    # HDBSCAN 에러 방지 최소 포인트 개수 검사
    min_required_points = max(
        params["min_cluster_size"],
        params["min_samples"] + 1
    )

    if len(non_ground_points) < min_required_points:
        handle_empty_result(frame_id)
        return

    # 클러스터링 수행
    clusterer = hdbscan.HDBSCAN(
        min_cluster_size=params["min_cluster_size"],
        min_samples=params["min_samples"],
        cluster_selection_epsilon=params["cluster_selection_epsilon"],
    )

    try:
        labels = clusterer.fit_predict(non_ground_points)
    except Exception:
        handle_empty_result(frame_id)
        return

    # 가까운 클러스터 병합
    labels = merge_close_clusters(non_ground_points, labels, max_gap=0.5)

    curr_centroids = []
    marker_array = MarkerArray()
    curr_marker_ids = set()
    marker_id = 0

    for cluster_id in set(labels):
        if cluster_id == -1:
            continue

        cluster_points = non_ground_points[labels == cluster_id]

        if len(cluster_points) == 0:
            continue

        # bbox 필터 통과 여부 확인
        if not filter_by_bounding_box(
            cluster_points,
            max_length=params["bbox_x_max"],
            max_width=params["bbox_y_max"],
            min_height=params["bbox_z_min"],
            max_height=params["bbox_z_max"]
        ):
            continue

        centroid = np.mean(cluster_points, axis=0)
        curr_centroids.append(centroid)

        if params["enable_rviz_markers"]:
            marker = Marker()
            marker.header.frame_id = frame_id
            marker.header.stamp = rospy.Time.now()
            marker.ns = "lidar_clusters"
            marker.id = marker_id
            marker.type = Marker.SPHERE
            marker.action = Marker.ADD
            marker.pose.position.x = centroid[0]
            marker.pose.position.y = centroid[1]
            marker.pose.position.z = centroid[2]
            marker.scale.x = 0.3
            marker.scale.y = 0.3
            marker.scale.z = 0.3
            marker.color.r = 0.0
            marker.color.g = 1.0
            marker.color.b = 0.0
            marker.color.a = 0.8
            marker_array.markers.append(marker)

            curr_marker_ids.add(marker_id)
            marker_id += 1

        # raw 클러스터 중심 위치 토픽 발행
        pt_msg = PointStamped()
        pt_msg.header.frame_id = frame_id
        pt_msg.header.stamp = rospy.Time.now()
        pt_msg.point.x = centroid[0]
        pt_msg.point.y = centroid[1]
        pt_msg.point.z = centroid[2]
        cluster_pos_pub.publish(pt_msg)

    # ★ [디버깅 추가] 필터를 통과한 Raw 클러스터가 존재할 때만 개수 출력
    if len(curr_centroids) > 0:
        rospy.loginfo(f"[LIDAR] Raw Clusters Detected: {len(curr_centroids)}")

    if params["enable_rviz_markers"]:
        removed_ids = prev_marker_ids - curr_marker_ids
        publish_delete_markers(marker_array, frame_id, "lidar_clusters", removed_ids)
        prev_marker_ids = curr_marker_ids
    else:
        prev_marker_ids = set()

    # 다중 프레임 트래킹으로 확정 장애물 판정
    confirmed_tracks = update_tracks(
        curr_centroids,
        match_dist=params["track_match_dist"],
        confirm_count=params["track_confirm_count"],
        max_miss=params["track_max_miss"],
    )

    # ★ [디버깅 추가] 트래킹 조건(confirm_count)을 만족하여 확정된 장애물이 있을 때만 개수 출력
    if len(confirmed_tracks) > 0:
        rospy.loginfo(f"[LIDAR] Confirmed Obstacles: {len(confirmed_tracks)}")

    confirmed_marker_array = MarkerArray()
    confirmed_curr_marker_ids = set()

    for obstacle_id, track in enumerate(confirmed_tracks):
        centroid = track["centroid"]

        if params["enable_rviz_markers"]:
            marker = Marker()
            marker.header.frame_id = frame_id
            marker.header.stamp = rospy.Time.now()
            marker.ns = "confirmed_obstacles"
            marker.id = obstacle_id
            marker.type = Marker.CUBE
            marker.action = Marker.ADD
            marker.pose.position.x = centroid[0]
            marker.pose.position.y = centroid[1]
            marker.pose.position.z = centroid[2]
            marker.scale.x = 0.4
            marker.scale.y = 0.4
            marker.scale.z = 0.4
            marker.color.r = 1.0
            marker.color.g = 0.0
            marker.color.b = 0.0
            marker.color.a = 0.9
            confirmed_marker_array.markers.append(marker)

            confirmed_curr_marker_ids.add(obstacle_id)

        # 확정 장애물 중심 위치 토픽 발행
        pt_msg = PointStamped()
        pt_msg.header.frame_id = frame_id
        pt_msg.header.stamp = rospy.Time.now()
        pt_msg.point.x = centroid[0]
        pt_msg.point.y = centroid[1]
        pt_msg.point.z = centroid[2]
        confirmed_pos_pub.publish(pt_msg)

    if params["enable_rviz_markers"]:
        removed_confirmed_ids = confirmed_prev_marker_ids - confirmed_curr_marker_ids
        publish_delete_markers(confirmed_marker_array, frame_id, "confirmed_obstacles", removed_confirmed_ids)
        confirmed_prev_marker_ids = confirmed_curr_marker_ids

        # RViz publish
        marker_pub.publish(marker_array)
        confirmed_marker_pub.publish(confirmed_marker_array)
    else:
        confirmed_prev_marker_ids = set()


# ROS 노드 초기화 및 실행
if __name__ == "__main__":
    rospy.init_node("lidar_clustering_node")
    params = get_ros_params()

    marker_pub = rospy.Publisher(
        "/lidar_clusters",
        MarkerArray,
        queue_size=1
    )

    confirmed_marker_pub = rospy.Publisher(
        "/confirmed_obstacles_markers",
        MarkerArray,
        queue_size=1
    )

    downsample_pub = rospy.Publisher(
        "/downsampled_points",
        PointCloud2,
        queue_size=1
    )

    cluster_pos_pub = rospy.Publisher(
        "/cluster_positions",
        PointStamped,
        queue_size=10
    )

    confirmed_pos_pub = rospy.Publisher(
        "/confirmed_obstacle_positions",
        PointStamped,
        queue_size=10
    )

    rospy.Subscriber(
        params["lidar_topic"],
        PointCloud2,
        pointcloud_callback,
        queue_size=1,
        buff_size=2**24  # 수신 속도 밀림 방지를 위한 큰 큐 버퍼 사이즈 유지
    )

    rospy.spin()
