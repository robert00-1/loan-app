
from fastapi import FastAPI, Depends, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel
from sqlalchemy.orm import Session

from app.database import Base, engine, SessionLocal
from app.models.user import User
from app.schemas.user import UserCreate, UserLogin, ProfileUpdate
from app.auth import create_access_token, get_current_user
from app.security import hash_password, verify_password
from app.models.loan import Loan
from app.schemas.loan import LoanCreate, LoanResponse, LoanListResponse
from app.models.repayment import Repayment
from app.models.visitor import Visitor
from app.models.login_history import LoginHistory
from app.schemas.repayment import RepaymentCreate, RepaymentResponse
from app.models.installment import Installment
from app.services.mpesa import stk_push
from app.services.b2c import b2c_payment
from app.services.loan_engine import evaluate_loan
from app.services.interest import calculate_interest

from datetime import datetime, timedelta
import math


class VisitorTrack(BaseModel):
    visitor_id: str
    page: str


Base.metadata.create_all(bind=engine)

app = FastAPI()

app.add_middleware(
    CORSMiddleware,
    allow_origins=[
        "http://localhost:5173",
        "http://127.0.0.1:5173",
        "https://loan-app-zeta-bice.vercel.app",
    ],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


def get_db():
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()


def normalize_phone(phone: str) -> str:
    phone = phone.strip().replace(" ", "")

    if phone.startswith("0"):
        return "254" + phone[1:]

    if phone.startswith("+254"):
        return phone[1:]

    return phone


def complete_loan_if_paid(loan: Loan, user: User):
    if loan.balance <= 0 and loan.status != "completed":
        loan.balance = 0
        loan.status = "completed"

        user.credit_score = min(user.credit_score + 10, 100)
        user.loan_limit += 5000
        user.total_loans_repaid += 1


@app.get("/")
def root():
    return {"message": "Loan API running"}


# --------------------------------------------------
# REGISTER
# --------------------------------------------------

@app.post("/register")
def register(
    user: UserCreate,
    request: Request,
    db: Session = Depends(get_db)
):
    existing_user = db.query(User).filter(
        User.email == user.email
    ).first()

    if existing_user:
        raise HTTPException(
            status_code=400,
            detail="Email already registered"
        )

    hashed_pw = hash_password(user.password)

    new_user = User(
        full_name=user.full_name,
        email=user.email,
        phone=user.phone,
        hashed_password=hashed_pw,
        loan_limit=2000,
        credit_score=50
    )

    db.add(new_user)
    db.commit()
    db.refresh(new_user)

    visitor_id = request.headers.get("X-Visitor-ID")

    if visitor_id:
        visitor = db.query(Visitor).filter(
            Visitor.visitor_id == visitor_id
        ).first()

        if visitor:
            visitor.registered = True
            visitor.last_seen = datetime.utcnow()
            visitor.last_page = "/register"
            db.commit()

    return {
        "message": "User registered successfully",
        "user_id": new_user.id
    }


# --------------------------------------------------
# LOGIN
# --------------------------------------------------

@app.post("/login")
def login(
    user: UserLogin,
    request: Request,
    db: Session = Depends(get_db)
):
    db_user = db.query(User).filter(
        User.email == user.email
    ).first()

    if not db_user:
        raise HTTPException(
            status_code=400,
            detail="Invalid credentials"
        )

    if not verify_password(
        user.password,
        db_user.hashed_password
    ):
        raise HTTPException(
            status_code=400,
            detail="Invalid credentials"
        )

    # Record successful login
    visitor_id = request.headers.get("X-Visitor-ID")

    login_record = LoginHistory(
        user_id=db_user.id,
        visitor_id=visitor_id
    )
    db.add(login_record)
    db.commit()

    token = create_access_token({
        "user_id": db_user.id
    })

    return {
        "access_token": token,
        "token_type": "bearer"
    }


# --------------------------------------------------
# CURRENT USER
# --------------------------------------------------

@app.get("/me")
def get_me(
    current_user=Depends(get_current_user),
    db: Session = Depends(get_db)
):
    db_user = db.query(User).filter(
        User.id == current_user["user_id"]
    ).first()

    if not db_user:
        raise HTTPException(
            status_code=404,
            detail="User not found"
        )

    return {
        "id": db_user.id,
        "full_name": db_user.full_name,
        "email": db_user.email,
        "phone": db_user.phone,
        "is_admin": db_user.is_admin,
        "registration_fee_paid": db_user.registration_fee_paid,
        "loan_limit": db_user.loan_limit,
        "wallet_balance": db_user.wallet_balance,
        "credit_score": db_user.credit_score,
        "total_loans_taken": db_user.total_loans_taken,
        "total_loans_repaid": db_user.total_loans_repaid,
    }


# --------------------------------------------------
# UPDATE PROFILE
# --------------------------------------------------

@app.put("/profile")
def update_profile(
    profile: ProfileUpdate,
    current_user=Depends(get_current_user),
    db: Session = Depends(get_db)
):
    db_user = db.query(User).filter(
        User.id == current_user["user_id"]
    ).first()

    if not db_user:
        raise HTTPException(
            status_code=404,
            detail="User not found"
        )

    db_user.national_id = profile.national_id
    db_user.gender = profile.gender
    db_user.marital_status = profile.marital_status
    db_user.county = profile.county
    db_user.city = profile.city
    db_user.address = profile.address
    db_user.occupation = profile.occupation
    db_user.employer = profile.employer
    db_user.monthly_income = profile.monthly_income
    db_user.employment_status = profile.employment_status
    db_user.next_of_kin = profile.next_of_kin
    db_user.next_of_kin_phone = profile.next_of_kin_phone

    db.commit()

    return {
        "message": "Profile updated successfully"
    }


# --------------------------------------------------
# APPLY FOR LOAN
# --------------------------------------------------

@app.post("/loans", response_model=LoanResponse)
def apply_loan(
    loan: LoanCreate,
    request: Request,
    current_user=Depends(get_current_user),
    db: Session = Depends(get_db)
):
    db_user = db.query(User).filter(
        User.id == current_user["user_id"]
    ).first()

    if not db_user:
        raise HTTPException(
            status_code=404,
            detail="User not found"
        )

    if not db_user.registration_fee_paid:
        raise HTTPException(
            status_code=400,
            detail="Please pay the KSh 5 registration fee first"
        )

    if db_user.credit_score < 40:
        raise HTTPException(
            status_code=400,
            detail="Your credit score is too low."
        )

    if loan.amount > db_user.loan_limit:
        raise HTTPException(
            status_code=400,
            detail="Requested amount exceeds your loan limit."
        )

    active_loan = db.query(Loan).filter(
        Loan.user_id == db_user.id,
        Loan.status == "approved",
        Loan.balance > 0
    ).first()

    if active_loan:
        raise HTTPException(
            status_code=400,
            detail="You already have an unpaid loan."
        )

    new_loan = Loan(
        user_id=current_user["user_id"],
        amount=loan.amount,
        purpose=loan.purpose,
        status="pending",
        amount_repaid=0,
        balance=loan.amount,
        due_date=datetime.utcnow() + timedelta(days=30)
    )

    db.add(new_loan)
    db.commit()
    db.refresh(new_loan)

    visitor_id = request.headers.get("X-Visitor-ID")

    if visitor_id:
        visitor = db.query(Visitor).filter(
            Visitor.visitor_id == visitor_id
        ).first()

        if visitor:
            visitor.applied_for_loan = True
            visitor.last_seen = datetime.utcnow()
            visitor.last_page = "/apply-loan"
            db.commit()

    return new_loan


# --------------------------------------------------
# MY LOANS
# --------------------------------------------------

@app.get("/loans", response_model=list[LoanListResponse])
def get_my_loans(
    current_user=Depends(get_current_user),
    db: Session = Depends(get_db)
):
    loans = db.query(Loan).filter(
        Loan.user_id == current_user["user_id"]
    ).all()

    return loans


# --------------------------------------------------
# GET LOAN INSTALLMENTS
# --------------------------------------------------

@app.get("/loans/{loan_id}/installments")
def get_installments(
    loan_id: int,
    current_user=Depends(get_current_user),
    db: Session = Depends(get_db)
):
    loan = db.query(Loan).filter(
        Loan.id == loan_id,
        Loan.user_id == current_user["user_id"]
    ).first()

    if not loan:
        raise HTTPException(
            status_code=404,
            detail="Loan not found"
        )

    installments = db.query(Installment).filter(
        Installment.loan_id == loan_id
    ).order_by(
        Installment.installment_number
    ).all()

    return installments


# --------------------------------------------------
# ADMIN: GET ALL LOANS
# --------------------------------------------------

@app.get("/admin/loans")
def get_all_loans(
    current_user=Depends(get_current_user),
    db: Session = Depends(get_db)
):
    db_user = db.query(User).filter(
        User.id == current_user["user_id"]
    ).first()

    if not db_user or not db_user.is_admin:
        raise HTTPException(
            status_code=403,
            detail="Admin access required"
        )

    return db.query(Loan).all()


# --------------------------------------------------
# ADMIN: APPROVE LOAN
# --------------------------------------------------

@app.put("/admin/loans/{loan_id}/approve")
def approve_loan(
    loan_id: int,
    current_user=Depends(get_current_user),
    db: Session = Depends(get_db)
):
    db_user = db.query(User).filter(
        User.id == current_user["user_id"]
    ).first()

    if not db_user or not db_user.is_admin:
        raise HTTPException(
            status_code=403,
            detail="Admin access required"
        )

    loan = db.query(Loan).filter(
        Loan.id == loan_id
    ).first()

    if not loan:
        raise HTTPException(
            status_code=404,
            detail="Loan not found"
        )

    if loan.status == "approved":
        raise HTTPException(
            status_code=400,
            detail="Loan already approved"
        )

    if loan.status != "pending":
        raise HTTPException(
            status_code=400,
            detail="Only pending loans can be approved"
        )

    user = db.query(User).filter(
        User.id == loan.user_id
    ).first()

    if not user:
        raise HTTPException(
            status_code=404,
            detail="Loan applicant not found"
        )

    if not user.phone:
        raise HTTPException(
            status_code=400,
            detail="User does not have a phone"
        )

    loan_info = calculate_interest(loan.amount)

    interest = loan_info["interest"]
    total_repayment = loan_info["total"]

    loan.status = "approved"
    loan.balance = total_repayment

    user.loan_limit += loan.amount
    user.total_loans_taken += 1
    user.wallet_balance += loan.amount

    # Calculate installments from total repayment, including interest.
    months = math.ceil(total_repayment / 2500)
    remaining_amount = total_repayment

    for i in range(months):
        amount = min(2500, remaining_amount)

        installment = Installment(
            loan_id=loan.id,
            installment_number=i + 1,
            amount=amount,
            amount_paid=0,
            due_date=datetime.utcnow() + timedelta(days=30 * (i + 1)),
            is_paid=False,
            late_fee=0,
            payment_status="pending"
        )

        db.add(installment)
        remaining_amount -= amount

    phone = normalize_phone(user.phone)

    response = b2c_payment(
        phone,
        loan.amount
    )

    print("B2C RESPONSE:", response)

    if response.get("ResponseCode") == "0":
        loan.conversation_id = response.get("ConversationID")
        loan.originator_conversation_id = response.get(
            "OriginatorConversationID"
        )
        loan.disbursement_status = "processing"
    else:
        loan.disbursement_status = "failed"

    db.commit()
    db.refresh(user)

    return {
        "message": "Loan approved",
        "borrowed": loan.amount,
        "interest": interest,
        "total_to_repay": total_repayment,
        "loan_id": loan.id,
        "status": loan.status,
        "disbursement": response
    }


# --------------------------------------------------
# ADMIN: REJECT LOAN
# --------------------------------------------------

@app.put("/admin/loans/{loan_id}/reject")
def reject_loan(
    loan_id: int,
    current_user=Depends(get_current_user),
    db: Session = Depends(get_db)
):
    db_user = db.query(User).filter(
        User.id == current_user["user_id"]
    ).first()

    if not db_user or not db_user.is_admin:
        raise HTTPException(
            status_code=403,
            detail="Admin access required"
        )

    loan = db.query(Loan).filter(
        Loan.id == loan_id
    ).first()

    if not loan:
        raise HTTPException(
            status_code=404,
            detail="Loan not found"
        )

    if loan.status == "approved":
        raise HTTPException(
            status_code=400,
            detail="Approved loans cannot be rejected"
        )

    if loan.status == "rejected":
        raise HTTPException(
            status_code=400,
            detail="Loan already rejected"
        )

    loan.status = "rejected"
    db.commit()

    return {
        "message": "Loan rejected",
        "loan_id": loan_id,
        "status": loan.status
    }


# --------------------------------------------------
# ADMIN STATS
# --------------------------------------------------

@app.get("/admin/stats")
def admin_stats(
    current_user=Depends(get_current_user),
    db: Session = Depends(get_db)
):
    db_user = db.query(User).filter(
        User.id == current_user["user_id"]
    ).first()

    if not db_user or not db_user.is_admin:
        raise HTTPException(
            status_code=403,
            detail="Admin access required"
        )

    return {
        "total_users": db.query(User).count(),
        "total_loans": db.query(Loan).count(),
        "approved_loans": db.query(Loan).filter(
            Loan.status == "approved"
        ).count(),
        "rejected_loans": db.query(Loan).filter(
            Loan.status == "rejected"
        ).count(),
        "pending_loans": db.query(Loan).filter(
            Loan.status == "pending"
        ).count()
    }


# --------------------------------------------------
# WALLET INSTALLMENT PAYMENT
# --------------------------------------------------

@app.post("/installments/{installment_id}/pay")
def pay_installment(
    installment_id: int,
    current_user=Depends(get_current_user),
    db: Session = Depends(get_db)
):
    installment = db.query(Installment).filter(
        Installment.id == installment_id
    ).first()

    if not installment:
        raise HTTPException(
            status_code=404,
            detail="Installment not found"
        )

    loan = db.query(Loan).filter(
        Loan.id == installment.loan_id,
        Loan.user_id == current_user["user_id"]
    ).first()

    if not loan:
        raise HTTPException(
            status_code=404,
            detail="Loan not found"
        )

    if loan.status != "approved":
        raise HTTPException(
            status_code=400,
            detail="Only approved loans can be repaid"
        )

    if installment.is_paid:
        raise HTTPException(
            status_code=400,
            detail="Installment already paid"
        )

    if installment.payment_status == "processing":
        raise HTTPException(
            status_code=400,
            detail="An M-Pesa payment is currently being processed"
        )

    user = db.query(User).filter(
        User.id == loan.user_id
    ).first()

    if not user:
        raise HTTPException(
            status_code=404,
            detail="User not found"
        )

    # Apply the late fee only once.
    if (
        installment.due_date
        and datetime.utcnow() > installment.due_date
        and installment.late_fee == 0
    ):
        installment.late_fee = 500
        loan.balance += 500

        user.credit_score = max(
            user.credit_score - 5,
            0
        )

    outstanding = (
        installment.amount
        + installment.late_fee
        - installment.amount_paid
    )

    if outstanding <= 0:
        installment.is_paid = True
        installment.payment_status = "paid"
        installment.paid_at = datetime.utcnow()
        db.commit()

        return {
            "message": "Installment already fully paid"
        }

    if user.wallet_balance < outstanding:
        raise HTTPException(
            status_code=400,
            detail="Insufficient wallet balance"
        )

    user.wallet_balance -= outstanding

    new_repayment = Repayment(
        loan_id=loan.id,
        amount=outstanding
    )

    db.add(new_repayment)

    installment.amount_paid += outstanding
    installment.is_paid = True
    installment.payment_status = "paid"
    installment.paid_at = datetime.utcnow()

    loan.amount_repaid += outstanding
    loan.balance = max(0, loan.balance - outstanding)

    complete_loan_if_paid(loan, user)

    db.commit()
    db.refresh(new_repayment)
    db.refresh(installment)
    db.refresh(loan)

    return {
        "message": "Installment paid successfully",
        "repayment": new_repayment,
        "installment_status": installment.payment_status,
        "amount_paid": installment.amount_paid,
        "remaining_loan_balance": loan.balance
    }


# --------------------------------------------------
# GET REPAYMENTS
# --------------------------------------------------

@app.get("/loans/{loan_id}/repayments")
def get_repayments(
    loan_id: int,
    current_user=Depends(get_current_user),
    db: Session = Depends(get_db)
):
    loan = db.query(Loan).filter(
        Loan.id == loan_id,
        Loan.user_id == current_user["user_id"]
    ).first()

    if not loan:
        raise HTTPException(
            status_code=404,
            detail="Loan not found"
        )

    repayments = db.query(Repayment).filter(
        Repayment.loan_id == loan_id
    ).all()

    return repayments


# --------------------------------------------------
# M-PESA CALLBACK
# --------------------------------------------------

@app.post("/mpesa/callback")
async def mpesa_callback(
    request: Request,
    db: Session = Depends(get_db)
):
    data = await request.json()

    print("========== M-PESA CALLBACK ==========")
    print(data)

    stk = data.get("Body", {}).get("stkCallback", {})

    checkout_request_id = stk.get("CheckoutRequestID")
    result_code = stk.get("ResultCode")
    result_desc = stk.get("ResultDesc", "")

    if not checkout_request_id:
        return {
            "ResultCode": 0,
            "ResultDesc": "Missing checkout request ID"
        }

    # ----------------------------------------------
    # REGISTRATION FEE CALLBACK
    # ----------------------------------------------

    user = db.query(User).filter(
        User.registration_checkout_request_id == checkout_request_id
    ).first()

    if user:
        if result_code == 0:
            user.registration_fee_paid = True
            print("Registration fee paid successfully.")
        else:
            user.registration_fee_paid = False
            print("Registration fee failed:", result_desc)

        user.registration_checkout_request_id = None
        db.commit()

        return {
            "ResultCode": 0,
            "ResultDesc": "Accepted"
        }

    # ----------------------------------------------
    # INSTALLMENT CALLBACK
    # ----------------------------------------------

    installment = db.query(Installment).filter(
        Installment.checkout_request_id == checkout_request_id
    ).first()

    if not installment:
        print("Installment not found for:", checkout_request_id)

        return {
            "ResultCode": 0,
            "ResultDesc": "Installment not found"
        }

    # Only process a callback for a payment awaiting a response.
    if installment.payment_status != "processing":
        return {
            "ResultCode": 0,
            "ResultDesc": "Payment already processed"
        }

    # PAYMENT FAILED
    if result_code != 0:
        installment.payment_status = "failed"
        db.commit()

        print("Payment failed:", result_desc)

        return {
            "ResultCode": 0,
            "ResultDesc": "Payment recorded as failed"
        }

    # PAYMENT SUCCESSFUL
    metadata = stk.get(
        "CallbackMetadata", {}
    ).get("Item", [])

    paid_amount = next(
        (
            item.get("Value")
            for item in metadata
            if item.get("Name") == "Amount"
        ),
        None
    )

    if paid_amount is None:
        installment.payment_status = "failed"
        db.commit()

        return {
            "ResultCode": 0,
            "ResultDesc": "Payment amount missing"
        }

    try:
        paid_amount = float(paid_amount)
    except (TypeError, ValueError):
        installment.payment_status = "failed"
        db.commit()

        return {
            "ResultCode": 0,
            "ResultDesc": "Invalid payment amount"
        }

    if paid_amount <= 0:
        installment.payment_status = "failed"
        db.commit()

        return {
            "ResultCode": 0,
            "ResultDesc": "Invalid payment amount"
        }

    loan = db.query(Loan).filter(
        Loan.id == installment.loan_id
    ).first()

    if not loan:
        installment.payment_status = "failed"
        db.commit()

        return {
            "ResultCode": 0,
            "ResultDesc": "Loan not found"
        }

    user = db.query(User).filter(
        User.id == loan.user_id
    ).first()

    if not user:
        installment.payment_status = "failed"
        db.commit()

        return {
            "ResultCode": 0,
            "ResultDesc": "User not found"
        }

    # Record the actual amount received.
    repayment = Repayment(
        loan_id=loan.id,
        amount=paid_amount
    )

    db.add(repayment)

    # Update the installment by the amount received.
    installment_total = (
        installment.amount + installment.late_fee
    )

    installment.amount_paid = min(
        installment.amount_paid + paid_amount,
        installment_total
    )

    if installment.amount_paid >= installment_total:
        installment.payment_status = "paid"
        installment.is_paid = True
        installment.paid_at = datetime.utcnow()
    else:
        installment.payment_status = "partial"
        installment.is_paid = False

    # Update the actual loan repayment and outstanding balance.
    loan.amount_repaid += paid_amount
    loan.balance = max(
        0,
        loan.balance - paid_amount
    )

    complete_loan_if_paid(loan, user)

    db.commit()

    print("M-PESA amount received:", paid_amount)
    print("Installment amount paid:", installment.amount_paid)
    print("Installment status:", installment.payment_status)
    print("Remaining loan balance:", loan.balance)

    return {
        "ResultCode": 0,
        "ResultDesc": "Accepted"
    }


# --------------------------------------------------
# B2C TIMEOUT CALLBACK
# --------------------------------------------------

@app.post("/mpesa/b2c/timeout")
async def b2c_timeout(
    request: Request,
    db: Session = Depends(get_db)
):
    data = await request.json()

    print("========== B2C TIMEOUT ==========")
    print(data)

    originator = data.get("OriginatorConversationID")

    loan = db.query(Loan).filter(
        Loan.originator_conversation_id == originator
    ).first()

    if loan:
        loan.disbursement_status = "timeout"
        db.commit()

    return {
        "ResultCode": 0,
        "ResultDesc": "Accepted"
    }


# --------------------------------------------------
# M-PESA INSTALLMENT STK PUSH
# --------------------------------------------------

@app.post("/installments/{installment_id}/stk")
def pay_installment_with_mpesa(
    installment_id: int,
    current_user=Depends(get_current_user),
    db: Session = Depends(get_db)
):
    installment = db.query(Installment).filter(
        Installment.id == installment_id
    ).first()

    if not installment:
        raise HTTPException(
            status_code=404,
            detail="Installment not found"
        )

    loan = db.query(Loan).filter(
        Loan.id == installment.loan_id,
        Loan.user_id == current_user["user_id"]
    ).first()

    if not loan:
        raise HTTPException(
            status_code=404,
            detail="Loan not found"
        )

    if loan.status != "approved":
        raise HTTPException(
            status_code=400,
            detail="Only approved loans can be repaid"
        )

    if installment.is_paid:
        raise HTTPException(
            status_code=400,
            detail="Installment already paid"
        )

    if installment.payment_status == "processing":
        raise HTTPException(
            status_code=400,
            detail="An M-Pesa payment is already processing"
        )

    user = db.query(User).filter(
        User.id == loan.user_id
    ).first()

    if not user or not user.phone:
        raise HTTPException(
            status_code=400,
            detail="User phone number not found"
        )

    phone = normalize_phone(user.phone)

    remaining_amount = (
        installment.amount
        + installment.late_fee
        - installment.amount_paid
    )

    if remaining_amount <= 0:
        raise HTTPException(
            status_code=400,
            detail="Installment already fully paid"
        )

    print("Phone from database:", user.phone)
    print("Phone sent to M-PESA:", phone)
    print("Installment outstanding:", remaining_amount)

    response = stk_push(
        phone,
        int(math.ceil(remaining_amount))
    )

    print("STK RESPONSE:", response)

    if response.get("ResponseCode") != "0":
        raise HTTPException(
            status_code=400,
            detail=response
        )

    checkout_request_id = response.get("CheckoutRequestID")
    merchant_request_id = response.get("MerchantRequestID")

    if not checkout_request_id:
        raise HTTPException(
            status_code=502,
            detail="M-Pesa did not return a checkout request ID"
        )

    installment.checkout_request_id = checkout_request_id
    installment.merchant_request_id = merchant_request_id
    installment.payment_status = "processing"

    db.commit()

    return {
        "message": "STK Push sent",
        "checkout_request_id": checkout_request_id,
        "response": response
    }


# --------------------------------------------------
# TEST WALLET
# --------------------------------------------------

@app.put("/test-wallet/{user_id}")
def test_wallet(
    user_id: int,
    db: Session = Depends(get_db)
):
    user = db.query(User).filter(
        User.id == user_id
    ).first()

    if not user:
        raise HTTPException(
            status_code=404,
            detail="User not found"
        )

    user.wallet_balance += 1000

    db.commit()
    db.refresh(user)

    return {
        "wallet_balance": user.wallet_balance
    }


# --------------------------------------------------
# REGISTRATION FEE PAYMENT
# --------------------------------------------------

@app.post("/registration-fee/pay")
def pay_registration_fee(
    current_user=Depends(get_current_user),
    db: Session = Depends(get_db)
):
    print("=== REGISTRATION FEE ENDPOINT HIT ===")

    user = db.query(User).filter(
        User.id == current_user["user_id"]
    ).first()

    if not user:
        raise HTTPException(
            status_code=404,
            detail="User not found"
        )

    if user.registration_fee_paid:
        raise HTTPException(
            status_code=400,
            detail="Registration fee already paid"
        )

    if not user.phone:
        raise HTTPException(
            status_code=400,
            detail="Phone number not found"
        )

    if user.registration_checkout_request_id:
        raise HTTPException(
            status_code=400,
            detail="Registration payment is already processing"
        )

    phone = normalize_phone(user.phone)

    response = stk_push(phone, 5)

    print("STK RESPONSE:", response)

    if response.get("ResponseCode") != "0":
        raise HTTPException(
            status_code=400,
            detail=response
        )

    user.registration_checkout_request_id = response.get(
        "CheckoutRequestID"
    )

    db.commit()

    return {
        "message": "Registration fee STK sent",
        "checkout_request_id": response.get(
            "CheckoutRequestID"
        ),
        "response": response
    }


# --------------------------------------------------
# REGISTRATION FEE STATUS
# --------------------------------------------------

@app.get("/registration-fee/status")
def registration_fee_status(
    current_user=Depends(get_current_user),
    db: Session = Depends(get_db)
):
    user = db.query(User).filter(
        User.id == current_user["user_id"]
    ).first()

    if not user:
        raise HTTPException(
            status_code=404,
            detail="User not found"
        )

    return {
        "registration_fee_paid": user.registration_fee_paid
    }


# --------------------------------------------------
# TRACK VISITORS
# --------------------------------------------------

@app.post("/visitors/track")
def track_visitor(
    data: VisitorTrack,
    db: Session = Depends(get_db)
):
    visitor = db.query(Visitor).filter(
        Visitor.visitor_id == data.visitor_id
    ).first()

    if visitor:
        visitor.last_seen = datetime.utcnow()
        visitor.last_page = data.page
    else:
        visitor = Visitor(
            visitor_id=data.visitor_id,
            last_page=data.page,
            registered=False,
            applied_for_loan=False
        )

        db.add(visitor)

    db.commit()

    return {
        "message": "Visitor tracked"
    }


# --------------------------------------------------
# ADMIN: GET VISITORS
# --------------------------------------------------

@app.get("/admin/visitors")
def get_visitors(
    current_user=Depends(get_current_user),
    db: Session = Depends(get_db)
):
    db_user = db.query(User).filter(
        User.id == current_user["user_id"]
    ).first()

    if not db_user:
        raise HTTPException(
            status_code=404,
            detail="User not found"
        )

    if not db_user.is_admin:
        raise HTTPException(
            status_code=403,
            detail="Admin access required"
        )

    visitors = db.query(Visitor).order_by(
        Visitor.last_seen.desc()
    ).all()

    return [
        {
            "id": visitor.id,
            "visitor_id": visitor.visitor_id,
            "first_seen": visitor.first_seen,
            "last_seen": visitor.last_seen,
            "last_page": visitor.last_page,
            "registered": visitor.registered,
            "applied_for_loan": visitor.applied_for_loan
        }
        for visitor in visitors
    ]

@app.get("/admin/login-history")
def get_login_history(
    current_user=Depends(get_current_user),
    db: Session = Depends(get_db)
):
    # Only admins can view login history
    admin = db.query(User).filter(
        User.id == current_user["user_id"]
    ).first()

    if not admin or not admin.is_admin:
        raise HTTPException(
            status_code=403,
            detail="Admin access required"
        )

    records = (
        db.query(LoginHistory, User)
        .join(User, LoginHistory.user_id == User.id)
        .order_by(LoginHistory.logged_in_at.desc())
        .all()
    )

    return [
        {
            "id": history.id,
            "user_id": account.id,
            "full_name": account.full_name,
            "email": account.email,
            "visitor_id": history.visitor_id,
            "logged_in_at": history.logged_in_at
        }
        for history, account in records
    ]

# --------------------------------------------------
# ADMIN: VISITOR STATS
# --------------------------------------------------

@app.get("/admin/visitor-stats")
def visitor_stats(
    current_user=Depends(get_current_user),
    db: Session = Depends(get_db)
):
    db_user = db.query(User).filter(
        User.id == current_user["user_id"]
    ).first()

    if not db_user:
        raise HTTPException(
            status_code=404,
            detail="User not found"
        )

    if not db_user.is_admin:
        raise HTTPException(
            status_code=403,
            detail="Admin access required"
        )

    total_visitors = db.query(Visitor).count()

    registered_visitors = db.query(Visitor).filter(
        Visitor.registered == True
    ).count()

    loan_applicants = db.query(Visitor).filter(
        Visitor.applied_for_loan == True
    ).count()

    return {
        "total_visitors": total_visitors,
        "registered_visitors": registered_visitors,
        "loan_applicants": loan_applicants
    }



