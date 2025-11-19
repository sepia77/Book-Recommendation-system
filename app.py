from flask import Flask, render_template, request, redirect, session, url_for, jsonify
import pickle
import urllib
import urllib.parse
from werkzeug.security import generate_password_hash, check_password_hash
from flask_sqlalchemy import SQLAlchemy
from sqlalchemy import and_, func
import re
import requests
from flask_migrate import Migrate
from authlib.integrations.flask_client import OAuth
from api_key import *
from datetime import datetime


popular_df = pickle.load(open('popular.pkl', 'rb'))
pt = pickle.load(open('pt.pkl', 'rb'))
books = pickle.load(open('books.pkl', 'rb'))
similarity_scores = pickle.load(open('similarity_scores.pkl', 'rb'))

app = Flask(__name__)
app.secret_key = "your_secret_key"

# Configure SQLAlchemy
app.config["SQLALCHEMY_DATABASE_URI"] = "sqlite:///users.db"
app.config["SQLALCHEMY_TRACK_MODIFICATIONS"] = False
db = SQLAlchemy(app)

oauth = OAuth(app)

google = oauth.register(
    name='google',
    client_id=CLIENT_ID,
    client_secret=CLIENT_SECRET,
    server_metadata_url="https://accounts.google.com/.well-known/openid-configuration",
    client_kwargs={"scope": "openid email profile"}
)


def normalize_title(title):
    return re.sub(r'\s*\(.*\)\s*', '', title).strip().lower()



# Database models
class User(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    username = db.Column(db.String(25), unique=True, nullable=False)
    password_hash = db.Column(db.String(150), nullable=True)

    def set_password(self, password):
        self.password_hash = generate_password_hash(password)

    def check_password(self, password):
        return check_password_hash(self.password_hash, password)

class Bookmark(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey('user.id'), nullable=False)
    book_title = db.Column(db.String(255), nullable=False)

    user = db.relationship('User', backref='bookmarks')



class Review(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    book_title = db.Column(db.String, nullable=False)  # or book_id if you have one
    user_email = db.Column(db.String, nullable=False)  # from logged-in user
    content = db.Column(db.Text, nullable=False)
    timestamp = db.Column(db.DateTime, default=datetime.utcnow)

    def __repr__(self):
        return f"<Review {self.book_title} by {self.user_email}>"


class Rating(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey('user.id'), nullable=False)
    book_title = db.Column(db.String(255), nullable=False)
    rating = db.Column(db.Float, nullable=False)
    timestamp = db.Column(db.DateTime, default=datetime.utcnow)

    __table_args__ = (db.UniqueConstraint('user_id', 'book_title', name='unique_user_book_rating'),)


def calculate_combined_rating(book_title, db_rating=None):
    # Get the original rating from popular_df
    original_rating = popular_df.loc[popular_df['Book-Title'] == book_title, 'avg_rating'].iloc[0]
    original_votes = popular_df.loc[popular_df['Book-Title'] == book_title, 'num_ratings'].iloc[0]

    # Get the number of database ratings
    db_votes = db.session.query(func.count(Rating.id)).filter_by(book_title=book_title).scalar()

    if db_votes == 0:
        return original_rating

    # If db_rating is not provided, calculate it
    if db_rating is None:
        db_rating = db.session.query(func.avg(Rating.rating)).filter_by(book_title=book_title).scalar()
        if db_rating is None:
            return original_rating

    # Calculate weighted average
    combined_rating = ((original_rating * original_votes) + (db_rating * db_votes)) / (original_votes + db_votes)
    return round(combined_rating, 2)


# Routes
@app.route('/')
def home():
    if "username" in session:
        return redirect(url_for('dashboard'))
    return render_template("index.html")

@app.route("/login", methods=["POST"])
def login():
    username = request.form['username']
    password = request.form["password"]
    user = User.query.filter_by(username=username).first()
    if user and user.check_password(password):
        session['username'] = username
        return redirect(url_for('dashboard'))
    return render_template("index.html")

@app.route("/register", methods=["POST"])
def register():
    username = request.form['username']
    password = request.form["password"]
    user = User.query.filter_by(username=username).first()
    if user:
        return render_template("index.html", error="User already exists")
    new_user = User(username=username)
    new_user.set_password(password)
    db.session.add(new_user)
    db.session.commit()
    session['username'] = username
    return redirect(url_for('dashboard'))

@app.route('/logout')
def logout():
    session.pop('username', None)
    return redirect(url_for('home'))

@app.route('/login/google')
def login_google():
    redirect_uri = url_for('authorize_google', _external=True)
    return google.authorize_redirect(redirect_uri)

@app.route('/authorize/google')
def authorize_google():
    try:
        token = google.authorize_access_token()

        # Fetch user info
        user_info = google.get('https://www.googleapis.com/oauth2/v3/userinfo').json()
        username = user_info.get('name')
        email = user_info.get('email')

        if not username:
            username = email

        if not email:
            return "Error: Could not retrieve user email", 400

        # Check if user already exists or create a new user
        user = User.query.filter_by(username=email).first()
        if not user:
            user = User(username=email)
            db.session.add(user)
            db.session.commit()

        session['username'] = email  # Use email as username for session
        session['email'] = email
        session['oauth_token'] = token

        return redirect(url_for('dashboard'))
    except Exception as e:
        app.logger.error(f"Error during Google OAuth: {str(e)}")
        return f"Error occurred during OAuth: {str(e)}", 500


@app.route('/dashboard')
def dashboard():
    if "username" not in session:
        return redirect(url_for('register'))

    # Use the updated popular_df directly
    rounded_ratings = [round(rating, 2) for rating in popular_df['avg_rating'].to_list()]

    return render_template('dashboard.html',
                           username=session['username'],
                           book_name=popular_df['Book-Title'].to_list(),
                           author=popular_df['Book-Author'].to_list(),
                           image=popular_df['Image-URL-M'].to_list(),
                           rating=rounded_ratings)


@app.route('/submit_rating', methods=['POST'])
def submit_rating():
    if "username" not in session:
        return jsonify({'success': False, 'error': 'Not authenticated'}), 401

    data = request.json
    book_title = data.get('title')
    rating_value = data.get('rating')

    if not book_title or not isinstance(rating_value, (int, float)) or rating_value < 0 or rating_value > 10:
        return jsonify({'success': False, 'error': 'Invalid rating'}), 400

    try:
        user = User.query.filter_by(username=session['username']).first()
        if not user:
            return jsonify({'success': False, 'error': 'User not found'}), 404

        # Update or create rating
        rating = Rating.query.filter_by(user_id=user.id, book_title=book_title).first()
        if rating:
            rating.rating = rating_value
        else:
            rating = Rating(user_id=user.id, book_title=book_title, rating=rating_value)
            db.session.add(rating)

        db.session.commit()

        # Recalculate average rating from DB
        db_avg_rating = db.session.query(func.avg(Rating.rating)).filter_by(book_title=book_title).scalar() or 0.0

        # Combined rating from function
        combined_rating = calculate_combined_rating(book_title, float(db_avg_rating))

        # Update popular_df inplace and sort
        global popular_df
        popular_df.loc[popular_df['Book-Title'] == book_title, 'avg_rating'] = combined_rating
        popular_df.sort_values(by='avg_rating', ascending=False, inplace=True)
        popular_df.reset_index(drop=True, inplace=True)

        books_data = {
            'titles': popular_df['Book-Title'].tolist(),
            'authors': popular_df['Book-Author'].tolist(),
            'images': popular_df['Image-URL-M'].tolist(),
            'ratings': [round(r, 2) for r in popular_df['avg_rating'].tolist()]
        }

        return jsonify({
            'success': True,
            'books_data': books_data,
            'new_average': round(combined_rating, 2)
        })

    except Exception as e:
        db.session.rollback()
        print(f"Error in submit_rating: {e}")
        return jsonify({'success': False, 'error': 'Server error'}), 500


@app.route('/book_summary/<title>')
def book_summary(title):
    try:
        book = popular_df[popular_df['Book-Title'] == title].iloc[0]
        return jsonify({
            'title': book['Book-Title'],
            'image': book['Image-URL-M']
        })
    except:
        return jsonify({'error': 'Book not found'}), 404




@app.route('/recommend')
def recommend_ui():
    return render_template('recommend.html')
@app.route('/recommend_books', methods=['POST'])
def recommend():
    user_input = request.form.get('user_input').lower()

    # Check if the book exists in the dataframe (case-insensitive)
    pt_lower = [book.lower() for book in pt.index]
    # Try to match from pt first
    if user_input in pt_lower:
        index = pt_lower.index(user_input)
        actual_title = pt.index[index]
    else:
        # Try to find close match from books
        matched = books[books['Book-Title'].str.lower() == user_input]
        if matched.empty:
            return render_template('recommend.html', data=None, message="No books found")
        actual_title = matched.iloc[0]['Book-Title']
        if actual_title not in pt.index:
            return render_template('recommend.html', data=None, message="No recommendations for this book")
        index = pt.index.get_loc(actual_title)

    # 🔹 Get the searched book's full details
    searched_df = books[books['Book-Title'].str.lower() == actual_title.lower()]
    searched_book = []
    searched_book.append(searched_df['Book-Title'].values[0])
    searched_book.append(searched_df['Book-Author'].values[0])
    searched_book.append(searched_df['Image-URL-M'].values[0])

    # 🔹 Get recommendations
    similar_items = sorted(list(enumerate(similarity_scores[index])), key=lambda x: x[1], reverse=True)[1:9]

    data = []
    for i in similar_items:
        item = []
        temp_df = books[books['Book-Title'] == pt.index[i[0]]]
        item.extend(list(temp_df.drop_duplicates('Book-Title')['Book-Title'].values))
        item.extend(list(temp_df.drop_duplicates('Book-Title')['Book-Author'].values))
        item.extend(list(temp_df.drop_duplicates('Book-Title')['Image-URL-M'].values))
        data.append(item)

    return render_template('recommend.html', data=data, searched_book=searched_book)


@app.route('/get_suggestions')
def get_suggestions():
    query = request.args.get('query', '').strip().lower()

    if not query:
        return jsonify({'suggestions': []})

    suggestions = [book for book in pt.index if query in book.lower()]

    return jsonify({'suggestions': suggestions[:10]})

@app.route('/add_bookmark', methods=['POST'])
def add_bookmark():
    if 'username' not in session:
        return jsonify({"message": "Unauthorized"}), 401

    data = request.get_json()
    book_id = data.get('book_id')

    try:
        username = session['username']
        user = User.query.filter_by(username=username).first()
        if not user:
            return jsonify({"message": "User not found"}), 404

        # Get book title from popular_df by index
        book_title = popular_df.iloc[book_id]['Book-Title']

        # Prevent duplicate bookmarks
        existing = Bookmark.query.filter_by(user_id=user.id, book_title=book_title).first()
        if existing:
            return jsonify({"message": "Already bookmarked"}), 200

        new_bookmark = Bookmark(user_id=user.id, book_title=book_title)
        db.session.add(new_bookmark)
        db.session.commit()

        return jsonify({"message": "Book bookmarked!"}), 200
    except Exception as e:
        return jsonify({"message": f"Error: {str(e)}"}), 500


@app.route('/bookmarks')
def show_bookmarks():
    if 'username' not in session:
        return redirect(url_for('home'))

    user = User.query.filter_by(username=session['username']).first()
    bookmarks = Bookmark.query.filter_by(user_id=user.id).all()
    bookmarked_books = []
    for bm in bookmarks:
        book_data = books[books['Book-Title'] == bm.book_title].drop_duplicates('Book-Title')
        if not book_data.empty:
            info = {
                'title': book_data['Book-Title'].values[0],
                'author': book_data['Book-Author'].values[0],
                'image': book_data['Image-URL-M'].values[0]
            }
            bookmarked_books.append(info)



    return render_template('bookmarks.html', books=bookmarked_books)



@app.route('/remove_bookmark', methods=['POST'])
def remove_bookmark():
    if 'username' not in session:
        return jsonify({'success': False, 'message': 'Unauthorized'}), 401

    data = request.get_json()
    book_title = data.get('book_title', '').strip()

    if not book_title:
        return jsonify({'success': False, 'message': 'Book title required'}), 400

    user = User.query.filter_by(username=session['username']).first()
    if not user:
        return jsonify({'success': False, 'message': 'User not found'}), 404

    # Normalize the book title by removing any parentheses and content inside
    normalized_title = re.sub(r'\s*\(.*\)\s*', '', book_title).strip()

    app.logger.info(f"Original title: {book_title}")
    app.logger.info(f"Normalized title: {normalized_title}")

    # Try to find the bookmark using normalized title
    bookmark = Bookmark.query.filter(
        and_(Bookmark.user_id == user.id, Bookmark.book_title.ilike(normalized_title))
    ).first()

    if not bookmark:
        # Log the existing bookmarks for this user to help debug
        existing_bookmarks = Bookmark.query.filter_by(user_id=user.id).all()
        app.logger.info(f"Existing bookmarks for {user.username}:")
        for bm in existing_bookmarks:
            app.logger.info(f" - {bm.book_title}")

    if bookmark:
        db.session.delete(bookmark)
        db.session.commit()
        return jsonify({'success': True, 'message': 'Bookmark removed successfully'}), 200
    else:
        return jsonify({'success': False, 'message': f'Bookmark not found for "{book_title}"'}), 404


@app.route('/add_bookmark_by_title', methods=['POST'])
def add_bookmark_by_title():
    if 'username' not in session:
        return jsonify({"message": "Unauthorized"}), 401

    data = request.get_json()
    book_title = data.get('book_title', '').strip()

    if not book_title:
        return jsonify({"message": "Book title required"}), 400

    user = User.query.filter_by(username=session['username']).first()
    if not user:
        return jsonify({"message": "User not found"}), 404

    # Prevent duplicate bookmarks
    existing = Bookmark.query.filter_by(user_id=user.id, book_title=book_title).first()
    if existing:
        return jsonify({"message": "Already bookmarked"}), 200

    new_bookmark = Bookmark(user_id=user.id, book_title=book_title)
    db.session.add(new_bookmark)
    db.session.commit()

    return jsonify({"message": "Book bookmarked!"}), 200

@app.route('/reviews', methods=['GET', 'POST'])
def reviews():
    if 'username' not in session:
        return redirect(url_for('home'))

    error = None
    current_user = session['username']

    if request.method == 'POST':
        book_title = request.form.get('book_title', '').strip()
        content = request.form.get('content', '').strip()

        if not book_title or not content:
            error = "Please fill in both the book title and review content."
        else:
            review = Review(user_email=current_user, book_title=book_title, content=content)
            db.session.add(review)
            db.session.commit()
            return redirect(url_for('reviews'))

    # Search filtering
    query = request.args.get('search', '')
    if query:
        matched_reviews = Review.query.filter(Review.book_title.ilike(f"%{query}%")).order_by(Review.timestamp.desc()).all()
    else:
        matched_reviews = Review.query.order_by(Review.timestamp.desc()).all()

    user = User.query.filter_by(username=current_user).first()
    user_bookmarks = Bookmark.query.filter_by(user_id=user.id).all()
    bookmarked_titles = {bm.book_title for bm in user_bookmarks}

    book_images = books.drop_duplicates('Book-Title').set_index('Book-Title')['Image-URL-M'].to_dict()

    bookmarked_reviews = []
    other_reviews = []

    for review in matched_reviews:
        image_url = book_images.get(review.book_title, None)

        review_info = {
            'id': review.id,  # ← Add the ID so we can target it for deletion
            'book_title': review.book_title,
            'user_email': review.user_email,
            'content': review.content,
            'timestamp': review.timestamp,
            'book_image': image_url,
            'is_bookmarked': review.book_title in bookmarked_titles
        }

        if review_info['is_bookmarked']:
            bookmarked_reviews.append(review_info)
        else:
            other_reviews.append(review_info)

    sorted_reviews = bookmarked_reviews + other_reviews

    return render_template(
        'reviews.html',
        reviews=sorted_reviews,
        books=books['Book-Title'].drop_duplicates().tolist(),
        error=error,
        user_email=current_user  # ← This is used to check ownership in the template
    )

@app.route('/delete_review/<int:review_id>', methods=['POST'])
def delete_review(review_id):
    if 'username' not in session:
        return redirect(url_for('home'))

    current_user = session['username']
    review = Review.query.get_or_404(review_id)

    if review.user_email != current_user:
        return "Unauthorized", 403

    db.session.delete(review)
    db.session.commit()
    return redirect(url_for('reviews'))






if __name__ == '__main__':
    with app.app_context():
        db.create_all()  # Create tables if they don't exist yet
    app.run(debug=True)
