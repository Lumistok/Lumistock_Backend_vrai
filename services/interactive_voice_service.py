"""Réponse vocale à une question posée à l'assistant."""

from models.user_model import UserModel
from services.ia_contexte import IAErreur, IANonConfiguree, appeler_ia, date_locale_texte, donnees_completes
from services.voix_ia import texte_en_mp3

CONSIGNES = """Tu es l'assistant vocal de Lumistock. {nom} ({role}) te pose une question sur {portee}.
Les données fournies contiennent le stock article par article, les ventes d'hier et d'aujourd'hui en détail
(articles, vendeurs, clients) et les chiffres des 30 derniers jours : cherche la réponse dedans avant de dire qu'elle manque.
Pour une question sur hier ou aujourd'hui, utilise la journée correspondante, pas les 30 jours.
Pour « ai-je gagné ou perdu ? » sur une période, réponds avec le résultat net de la PÉRIODE DEMANDÉE (ou du mois cité)
et dis clairement gain ou perte, avec la marge et les charges.
Réponds directement, en 80 mots maximum, uniquement à partir de ces données, sans rien inventer. Si la réponse n'y figure vraiment pas,
dis-le en une phrase et indique l'écran de l'application où la trouver (Tableau de bord, Articles, Clients, Rapports).
Texte destiné à être lu à voix haute : phrases simples, montants arrondis, aucune liste, aucun symbole, aucun Markdown. Français."""


class InteractiveVoiceService:
    @staticmethod
    def get_answer_text(user_id, magasin_id, question):
        user = UserModel.get_user_by_id(user_id)
        if not user or not user.get("magasin_id"):
            return "Je n'ai pas trouvé les informations de votre compte."
        nom = (user.get("first_name") or user.get("name") or "").strip() or "Bonjour"
        role = {"admin": "administrateur", "manager": "manager"}.get(user.get("role"), "gérant")
        try:
            return appeler_ia(
                [
                    {"role": "system", "content": CONSIGNES.format(
                        nom=nom, role=role,
                        portee="son magasin (tout le stock et toutes les ventes)" if user.get("role") in ("admin", "manager")
                        else "ses ventes et son propre stock")},
                    {"role": "user", "content": f"Nous sommes le {date_locale_texte()}.\n\nDONNÉES :\n{donnees_completes(user, question)}\n\nQUESTION : {question}"},
                ],
                temperature=0.4,
                max_tokens=350,
            )
        except IANonConfiguree:
            return "L'assistant vocal n'est pas encore configuré sur ce serveur."
        except IAErreur:
            return "Désolé, je ne peux pas répondre pour le moment. Réessayez dans quelques instants."

    @staticmethod
    def generate_mp3(user_id, magasin_id, question):
        return texte_en_mp3(InteractiveVoiceService.get_answer_text(user_id, magasin_id, question), "reponse")


interactive_voice_service = InteractiveVoiceService()
