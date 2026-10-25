from langchain_core.documents import Document
from langchain_community.vectorstores import FAISS
from dotenv import load_dotenv
load_dotenv()
from langchain_openai import OpenAIEmbeddings
import os # import os to check if the vector store i.e. FAISS exists
from error_utils import normalize_error

def add_error_to_vector_db(error_message, error_id):    #turns the error into vectors for the LLM to process
    try:
        embedder = OpenAIEmbeddings(model="text-embedding-3-small")  # use OpenAI to turn error msgs/strings into embeddings

        # Same normalized form db_app.py stores, so emails/values are masked and repeats match
        error_doc = Document(page_content=normalize_error(error_message), metadata={"error_id": error_id})   #metadata links it to the original error log ID

        if os.path.exists("faiss_index"):   #check if the FAISS index already exists
            vectorstore = FAISS.load_local("faiss_index", embedder, allow_dangerous_deserialization=True)  # the index is our own file
            vectorstore.add_documents([error_doc])  # if yes then Add the error document to the existing vector store
        else:
            vectorstore = FAISS.from_documents([error_doc], embedder)  # or else Create a new vector store with the error document

        vectorstore.save_local("faiss_index")    #this writes the updated state (with my new error) to disk
        print("✅ Error embedded and stored in FAISS.")
    
    except Exception as e:
        print(f" Failed to embed/store error: {e}")
