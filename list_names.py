from google.cloud import firestore

db = firestore.Client()
texts_ref = db.collection("texts")
docs = texts_ref.stream()

names = []
for doc in docs:
    data = doc.to_dict()
    names.append(data.get("text"))

print("All names in DB:", names)

