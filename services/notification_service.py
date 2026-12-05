# services/notification_service.py 
from models.notification_model import NotificationModel 
from models.user_model import UserModel
from models.client_model import ClientModel

# notifier_manager_ristourne(result.inserted_id,  livraison["client_id"], livraison["montant_total"], livraison["montant_paye"], livraison["ristourne"], livraison["action_manager"])




def notifier_manager_ristourne(livraison_id, client_id, livreur_id , montant_total, montant_paye, ristourne, date_livraison):
    """Prévient le manager qu'une vente avec ristourne attend sa validation."""
    client_data = ClientModel.get_client_by_id(client_id) or {}
    nom_client = (client_data.get("nom") or "").strip() or "inconnu"

    livreur_data = UserModel.get_user_by_id(livreur_id) or {}
    nom_livreur = f"{livreur_data.get('first_name', '')} {livreur_data.get('name', '')}".strip() or "un membre de l'équipe"

    def montant(v):
        try:
            return f"{float(v or 0):,.0f}".replace(",", " ")
        except (TypeError, ValueError):
            return str(v)

    quand = f"du {date_livraison:%d/%m/%Y} " if hasattr(date_livraison, "strftime") else ""
    NotificationModel.create_notification({
        "title": "Vente avec ristourne",
        "message": (f"Vente {quand}par {nom_livreur} au client {nom_client} : total {montant(montant_total)}, "
                    f"payé {montant(montant_paye)}, ristourne {montant(ristourne)}. "
                    "Ouvrez la vente pour valider ou refuser la ristourne."),
        "type": "warning",
        # Lien vers la fiche de la vente (avant : /livraisons/…, page inexistante).
        "lien": f"/admin/dashboard/deliverys/detaillivrason/{livraison_id}",
    })
