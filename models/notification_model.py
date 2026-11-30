# models/notitifaction_model.py

from datetime import datetime
from bson import ObjectId
from extensions import db
from utils.inject_magasin_id import inject_magasin_id
from utils.dates import iso_utc



class NotificationModel:
    @staticmethod
    def get_collection():
        return db.tables.notifications
    
    
    
   
    @staticmethod
    def create_notification(data):
        """
        Crée une nouvelle notification.
        """
        data = inject_magasin_id(data)
        
        notification = {
            "title": data["title"],
            "message": data["message"],
            "type": data.get("type", "info"),
            "lien": data.get("lien"),
            "timestamp": datetime.utcnow(),
            "created_at": datetime.utcnow(),
            "vu": False,
            "archivee": False,
            "magasin_id": ObjectId(data["magasin_id"]) 
        }
        
        result = NotificationModel.get_collection().insert_one(notification)
        return str(result.inserted_id)

    @staticmethod
    def _id(valeur):
        try:
            return ObjectId(valeur)
        except Exception:
            return None

    @staticmethod
    def get_notifications(magasin_id, limite=50):
        """Notifications non lues et non archivées du magasin, les plus récentes d'abord."""
        notifications = (
            NotificationModel.get_collection()
            .find({"vu": False, "archivee": {"$ne": True}, "magasin_id": ObjectId(magasin_id)})
            .sort("created_at", -1)
            .limit(limite)
        )
        return [{
            "id": str(n["_id"]),
            "title": n.get("title") or "",
            "message": n.get("message") or "",
            "type": n.get("type") or "info",
            "lien": n.get("lien"),
            "vu": n.get("vu", False),
            "archivee": n.get("archivee", False),
            "created_at": iso_utc(n["created_at"]),
        } for n in notifications]

    @staticmethod
    def marquer_comme_vu(notification_id, magasin_id):
        """Marque comme lue une notification du magasin (False si introuvable)."""
        oid = NotificationModel._id(notification_id)
        if oid is None:
            return False
        result = NotificationModel.get_collection().update_one(
            {"_id": oid, "magasin_id": ObjectId(magasin_id)},
            {"$set": {"vu": True}},
        )
        return result.matched_count > 0

    @staticmethod
    def marquer_tout_vu(magasin_id):
        """Marque comme lues toutes les notifications du magasin ; renvoie leur nombre."""
        result = NotificationModel.get_collection().update_many(
            {"vu": False, "magasin_id": ObjectId(magasin_id)},
            {"$set": {"vu": True}},
        )
        return result.modified_count

    @staticmethod
    def archiver_notification(notification_id, magasin_id):
        """Archive une notification du magasin (False si introuvable)."""
        oid = NotificationModel._id(notification_id)
        if oid is None:
            return False
        result = NotificationModel.get_collection().update_one(
            {"_id": oid, "magasin_id": ObjectId(magasin_id)},
            {"$set": {"archivee": True}},
        )
        return result.matched_count > 0
