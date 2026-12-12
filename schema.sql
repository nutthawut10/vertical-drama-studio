CREATE DATABASE IF NOT EXISTS vertical_drama_os CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci;
USE vertical_drama_os;

CREATE TABLE IF NOT EXISTS users (
  id INT AUTO_INCREMENT PRIMARY KEY,
  email VARCHAR(255) NOT NULL UNIQUE,
  username VARCHAR(64) NULL UNIQUE,
  password_hash VARCHAR(255) NOT NULL,
  full_name VARCHAR(150) NOT NULL,
  role ENUM('user', 'admin') DEFAULT 'user',
  plan_tier ENUM('free', 'creator', 'studio') DEFAULT 'free',
  monthly_budget_usd DECIMAL(10, 2) DEFAULT 100.00,
  is_active BOOLEAN DEFAULT TRUE,
  email_verified BOOLEAN DEFAULT FALSE,
  google_sub VARCHAR(64) NULL,
  reset_token VARCHAR(128) NULL,
  reset_expires DATETIME NULL,
  created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

CREATE TABLE IF NOT EXISTS user_api_keys (
  id INT AUTO_INCREMENT PRIMARY KEY,
  user_id INT NOT NULL,
  provider ENUM('gemini', 'claude', 'kling', 'runway', 'elevenlabs', 'tiktok', 'youtube', 'meta', 'openrouter', 'ai_gateway') NOT NULL,
  encrypted_key TEXT NOT NULL,
  is_valid BOOLEAN DEFAULT TRUE,
  updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
  FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE,
  UNIQUE KEY unique_user_provider (user_id, provider)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

CREATE TABLE IF NOT EXISTS series_projects (
  id INT AUTO_INCREMENT PRIMARY KEY,
  user_id INT NOT NULL,
  title VARCHAR(255) NOT NULL,
  genre VARCHAR(100) NOT NULL,
  synopsis TEXT,
  visual_style VARCHAR(150) DEFAULT 'Cinematic Korean Vertical Drama, 8k, realistic lighting',
  default_aspect_ratio ENUM('9:16', '4:5', '16:9') DEFAULT '9:16',
  routing_mode ENUM('auto_cost_optimizer', 'manual') DEFAULT 'auto_cost_optimizer',
  target_audience VARCHAR(150) DEFAULT 'ผู้ชมซีรีย์สั้นอายุ 18-35',
  episode_target INT DEFAULT 10,
  idea TEXT,
  created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
  FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

CREATE TABLE IF NOT EXISTS series_characters (
  id INT AUTO_INCREMENT PRIMARY KEY,
  series_id INT NOT NULL,
  name VARCHAR(100) NOT NULL,
  role_type ENUM('protagonist', 'antagonist', 'supporting') DEFAULT 'protagonist',
  appearance_prompt TEXT NOT NULL,
  voice_id VARCHAR(100) DEFAULT 'th-TH-PremwadeeNeural',
  reference_image_path VARCHAR(500),
  FOREIGN KEY (series_id) REFERENCES series_projects(id) ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

CREATE TABLE IF NOT EXISTS episodes (
  id INT AUTO_INCREMENT PRIMARY KEY,
  series_id INT NOT NULL,
  episode_number INT NOT NULL,
  title VARCHAR(255) NOT NULL,
  cliffhanger_hook TEXT,
  status ENUM('draft', 'queued', 'rendering', 'ready', 'published', 'failed') DEFAULT 'draft',
  estimated_cost_usd DECIMAL(10, 4) DEFAULT 0.0000,
  actual_cost_usd DECIMAL(10, 4) DEFAULT 0.0000,
  final_video_9_16 VARCHAR(500),
  final_video_4_5 VARCHAR(500),
  final_video_16_9 VARCHAR(500),
  created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
  FOREIGN KEY (series_id) REFERENCES series_projects(id) ON DELETE CASCADE,
  UNIQUE KEY unique_series_episode (series_id, episode_number)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

CREATE TABLE IF NOT EXISTS episode_scenes (
  id INT AUTO_INCREMENT PRIMARY KEY,
  episode_id INT NOT NULL,
  scene_order INT NOT NULL,
  duration_sec INT DEFAULT 6,
  camera_movement VARCHAR(100),
  dialogue_text TEXT,
  speaker_character_id INT NULL,
  visual_prompt TEXT NOT NULL,
  video_provider ENUM('colab_wan21', 'google_veo_lite', 'kling_omni', 'runway_gen4', 'google_veo_fast', 'google_veo_standard') DEFAULT 'colab_wan21',
  recommendation_reason VARCHAR(255) NULL,
  scene_cost_usd DECIMAL(10, 4) DEFAULT 0.0000,
  clip_path VARCHAR(500),
  audio_path VARCHAR(500),
  render_note VARCHAR(255) NULL,
  status ENUM('pending', 'generating', 'completed', 'failed') DEFAULT 'pending',
  FOREIGN KEY (episode_id) REFERENCES episodes(id) ON DELETE CASCADE,
  FOREIGN KEY (speaker_character_id) REFERENCES series_characters(id) ON DELETE SET NULL
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

CREATE TABLE IF NOT EXISTS render_jobs (
  id INT AUTO_INCREMENT PRIMARY KEY,
  episode_id INT NOT NULL,
  celery_task_id VARCHAR(255),
  current_step VARCHAR(100) DEFAULT 'queued',
  progress_percent INT DEFAULT 0,
  retry_count INT DEFAULT 0,
  target_scene_id INT NULL,
  error_log TEXT,
  started_at TIMESTAMP NULL,
  completed_at TIMESTAMP NULL,
  FOREIGN KEY (episode_id) REFERENCES episodes(id) ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

CREATE TABLE IF NOT EXISTS publish_schedules (
  id INT AUTO_INCREMENT PRIMARY KEY,
  episode_id INT NOT NULL,
  platform ENUM('tiktok', 'youtube_shorts', 'instagram_reels', 'facebook_reels') NOT NULL,
  scheduled_at DATETIME NOT NULL,
  caption TEXT,
  pinned_comment TEXT,
  publish_status ENUM('scheduled', 'publishing', 'published', 'failed') DEFAULT 'scheduled',
  platform_post_url VARCHAR(500),
  views_count INT DEFAULT 0,
  completion_rate DECIMAL(5, 2) DEFAULT 0.00,
  subscribers_gained INT DEFAULT 0,
  last_error VARCHAR(500) NULL,
  FOREIGN KEY (episode_id) REFERENCES episodes(id) ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;
