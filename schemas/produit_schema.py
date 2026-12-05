# schemas/produit_schema.py

from marshmallow import Schema, fields, validate


# Ajout de la classe ConditionnementSchema pour la validation des conditionnements
class ConditionnementSchema(Schema):
    nom = fields.String(required=True)
    # Facteur saisi, ou calculé si le conditionnement en contient un autre
    # (palette = 84 packs) : les règles sont dans services/conditionnements.py.
    facteur = fields.Integer(required=False, allow_none=True, validate=validate.Range(min=1))
    prix_conditionnement = fields.Float(validate=validate.Range(min=0))  # optionnel
    contenu_nom = fields.String(required=False, allow_none=True)
    contenu_nombre = fields.Integer(required=False, allow_none=True)

class ConditionnementUpdateSchema(Schema):
    _id = fields.String(required=False)  # Si fourni, indique une MAJ
    nom = fields.String(required=True)
    # Facteur saisi, ou calculé si le conditionnement en contient un autre
    # (palette = 84 packs) : les règles sont dans services/conditionnements.py.
    facteur = fields.Integer(required=False, allow_none=True, validate=validate.Range(min=1))
    prix_conditionnement = fields.Float(validate=validate.Range(min=0))  # optionnel
    contenu_nom = fields.String(required=False, allow_none=True)
    contenu_nombre = fields.Integer(required=False, allow_none=True)


OBLIGATOIRE = {"required": "Champ obligatoire."}


class CreateProduitSchema(Schema):
    # Obligatoires : nom, prix de vente, coût d'achat (premier lot de la
    # valorisation CMUP/FIFO/LIFO : 0 accepté s'il est saisi), quantité, unité.
    nom = fields.String(required=True, validate=validate.Length(min=1), error_messages=OBLIGATOIRE)
    description = fields.String()
    prix = fields.Float(required=True, validate=validate.Range(min=0), error_messages=OBLIGATOIRE)
    prix_achat = fields.Float(required=True, validate=validate.Range(min=0), error_messages=OBLIGATOIRE)
    quantite = fields.Integer(required=True, validate=validate.Range(min=0), error_messages=OBLIGATOIRE)
    categorie_id = fields.String(required=False)
    fournisseur_id = fields.String(required=False)
    magasin_id = fields.String(required=False)
    unite = fields.String(required=True, validate=validate.Length(min=1), error_messages=OBLIGATOIRE)
    code_barre = fields.String(required=False)
    image = fields.String()
    conditionnements = fields.List(fields.Nested(ConditionnementSchema()), required=False)
    date_peremption = fields.String(required=False)
    seuil_alerte = fields.Integer(required=False, validate=validate.Range(min=0))
    reference_fournisseur = fields.String(required=False)
    admin_id = fields.String(required=False)  # ID de l'utilisateur qui crée le produit
    # Suivi par numéro de série : un numéro par unité du stock initial.
    suivi_serie = fields.Boolean(required=False)
    numeros_serie = fields.List(fields.String(), required=False)

    
    
class UpdateProduitSchema(Schema):
    nom = fields.String()
    description = fields.String()
    prix = fields.Float(validate=validate.Range(min=0))
    prix_achat = fields.Float(validate=validate.Range(min=0))  # Nouveau champ
    quantite = fields.Integer(required=False, validate=validate.Range(min=0))
    categorie_id = fields.String()
    fournisseur_id = fields.String()
    unite = fields.String(required=False)
    code_barre = fields.String(required=False)
    image_url = fields.String()
    conditionnements = fields.List(fields.Nested(ConditionnementUpdateSchema()), required=False)
    date_peremption = fields.String(required=False)
    seuil_alerte = fields.Integer(required=False, validate=validate.Range(min=0))
    reference_fournisseur = fields.String(required=False)
    admin_id = fields.String(required=False)  # ID de l'utilisateur qui met à jour le produit
    suivi_serie = fields.Boolean(required=False)
    numeros_serie = fields.List(fields.String(), required=False)

class ExpiredProductSchema(Schema):
    quantite = fields.Integer(required=True, validate=validate.Range(min=1))
    type_avarie = fields.String(required=False)  # perime, casse, vol, deteriore, autre
    description = fields.String(required=False)  # Détails de l'avarie
    responsable = fields.String(required=False)  # Personne qui signale
    numeros_serie = fields.List(fields.String(), required=False)  # unités avariées (articles suivis)


class SolderAvarieSchema(Schema):
    quantite = fields.Integer(required=True, validate=validate.Range(min=1))
    prix_solde = fields.Float(required=True, validate=validate.Range(min=0))
    note = fields.String(required=False, validate=validate.Length(max=200))
