import time
import threading
from datetime import datetime, timedelta
from config import db, app
from models import PHData, TDSData, TemperatureHumidityData, ProactiveInsight, PlantStageStatus
import traceback

class InsightEngine:
    def __init__(self):
        self.running = False
        self.thread = None

    def start(self):
        if not self.running:
            self.running = True
            self.thread = threading.Thread(target=self._engine_loop, daemon=True)
            self.thread.start()
            print("INFO: InsightEngine started.")

    def stop(self):
        self.running = False
        if self.thread:
            self.thread.join(timeout=2.0)

    def _engine_loop(self):
        # Initial wait to let system boot and collect some data
        time.sleep(60) 
        while self.running:
            try:
                with app.app_context():
                    self._evaluate_rules()
            except Exception as e:
                print(f"ERROR: InsightEngine encountered an exception: {e}")
                traceback.print_exc()
            
            # Run evaluation every 15 minutes
            for _ in range(15 * 60):
                if not self.running:
                    break
                time.sleep(1)

    def _evaluate_rules(self):
        now = datetime.utcnow()
        one_hour_ago = now - timedelta(hours=1)
        four_hours_ago = now - timedelta(hours=4)

        # Helper to get the average value in a time window
        def get_avg(model, column, start_time, end_time):
            # Only use non-drain-cycle readings for EC
            query = db.session.query(db.func.avg(column)).filter(
                model.date >= start_time,
                model.date <= end_time
            )
            # In SQLite, if column is from PHData, it uses 'timestamp'
            if model == PHData:
                query = db.session.query(db.func.avg(column)).filter(
                    model.timestamp >= start_time,
                    model.timestamp <= end_time
                )
            res = query.scalar()
            return res if res is not None else None

        # Fetch recent 1h and 4h averages
        ec_now_avg = get_avg(TDSData, TDSData.tds_value, now - timedelta(minutes=15), now)
        ec_1h_avg = get_avg(TDSData, TDSData.tds_value, one_hour_ago - timedelta(minutes=15), one_hour_ago)
        
        ph_now_avg = get_avg(PHData, PHData.ph_value, now - timedelta(minutes=15), now)
        ph_4h_avg = get_avg(PHData, PHData.ph_value, four_hours_ago - timedelta(minutes=15), four_hours_ago)
        
        air_temp_avg = get_avg(TemperatureHumidityData, TemperatureHumidityData.temperature, one_hour_ago, now)
        humidity_avg = get_avg(TemperatureHumidityData, TemperatureHumidityData.humidity, one_hour_ago, now)

        # Require enough data to form a trend
        if None in [ec_now_avg, ec_1h_avg, ph_now_avg, ph_4h_avg]:
            return

        # Calculate deltas
        ec_delta_1h = ec_now_avg - ec_1h_avg
        ph_delta_4h = ph_now_avg - ph_4h_avg

        # Rule 1: Hot/Dry Environment
        if ec_delta_1h > 0.15 and (air_temp_avg is not None and air_temp_avg > 28.0) and (humidity_avg is not None and humidity_avg < 45.0):
            self._generate_insight(
                "HOT_DRY_ENV",
                "WARNING",
                "High Evaporation Detected",
                "Plants are drinking water faster than nutrients due to high heat/low humidity. This concentrates the reservoir EC. Consider adding plain water or shading the plants."
            )

        # Rule 2: Hungry Plants
        elif ec_delta_1h < -0.15 and abs(ph_delta_4h) < 0.2:
            self._generate_insight(
                "HUNGRY_PLANTS",
                "INFO",
                "Heavy Feeding Activity",
                "EC is dropping quickly while pH remains stable. Your plants are feeding heavily. You may want to increase your target EC slightly for optimal growth."
            )
            
        # Rule 3: Nutrient Lockout
        elif ec_delta_1h > 0.05 and abs(ph_delta_4h) > 0.5:
            self._generate_insight(
                "NUTRIENT_LOCKOUT",
                "DANGER",
                "Potential Nutrient Lockout",
                "EC isn't dropping while pH is drifting significantly. This indicates the plants aren't feeding. Severe pH drift might be causing nutrient lockout. Check roots for rot."
            )

        # Rule 4: Root Zone Bacteria
        elif ph_delta_4h < -0.6 and abs(ec_delta_1h) < 0.1:
            self._generate_insight(
                "ROOT_BACTERIA",
                "DANGER",
                "Rapid pH Drop",
                "Rapid unexplained pH drops often indicate bacterial activity or root rot in the reservoir. Inspect roots immediately and consider a reservoir flush."
            )

    def _generate_insight(self, rule_key, severity, title, message):
        # Anti-flapping: check if an identical insight was generated in the last 24 hours
        cutoff = datetime.utcnow() - timedelta(hours=24)
        recent_insight = ProactiveInsight.query.filter(
            ProactiveInsight.title == title,
            ProactiveInsight.created_at >= cutoff
        ).first()

        if recent_insight:
            return  # Already alerted recently

        new_insight = ProactiveInsight(
            severity=severity,
            title=title,
            message=message,
            is_read=False,
            created_at=datetime.utcnow()
        )
        db.session.add(new_insight)
        db.session.commit()
        print(f"INFO: Generated new ProactiveInsight: {title}")

# Singleton instance
insight_engine = InsightEngine()
