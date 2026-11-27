"""Generate 11 made-up sample documents (PDF and PNG) into samples/out/.

All people and companies are fictional. Run: python samples/make_samples.py
"""
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

OUT = Path(__file__).parent / "out"
W, H = 1240, 1650  # roughly A4 at 150 dpi


def font(size, bold=False):
    names = ["arialbd.ttf", "DejaVuSans-Bold.ttf"] if bold else ["arial.ttf", "DejaVuSans.ttf"]
    for n in names:
        try:
            return ImageFont.truetype(n, size)
        except OSError:
            continue
    return ImageFont.load_default(size)


def render(title, lines):
    img = Image.new("RGB", (W, H), "white")
    d = ImageDraw.Draw(img)
    d.rectangle([0, 0, W, 150], fill=(30, 60, 110))
    d.text((60, 45), title, font=font(60, True), fill="white")
    y = 220
    for line in lines:
        bold = line.startswith("#")
        text = line.lstrip("#")
        d.text((60, y), text, font=font(40, bold), fill="black")
        y += 62 if text else 30
    return img


DOCS = [
    ("receipt_greenleaf_market.png", "Greenleaf Market", [
        "RECEIPT", "Date: 2026-11-03", "Cashier: Sam", "",
        "Oat milk 1L ............ $3.50", "Sourdough loaf ......... $5.25",
        "Free-range eggs ........ $4.80", "Tomatoes 1kg ........... $3.95", "",
        "#TOTAL: $17.50", "Paid by: Visa ending 4242", "Thank you for shopping with us!"]),
    ("receipt_pagebound_books.pdf", "Pagebound Books", [
        "RECEIPT", "Date: 2026-10-21", "Customer: Alex Rivera", "",
        "The Quiet Orchard (hardcover) ... $24.00", "Reading lamp ................... $18.99", "",
        "#TOTAL PAID: $42.99", "Payment: Mastercard", "Receipt no. PB-20931"]),
    ("bill_northgrid_electric.pdf", "Northgrid Electric", [
        "ELECTRICITY BILL", "Account holder: Alex Rivera",
        "Account number: NG-5530-1187", "Billing period: Oct 1 - Oct 31, 2026", "",
        "Usage: 412 kWh", "#AMOUNT DUE: $86.40", "#DUE DATE: December 9, 2026", "",
        "Late payments incur a $10 fee.", "Pay online at northgrid.example"]),
    ("receipt_northgrid_payment.pdf", "Northgrid Electric", [
        "PAYMENT RECEIPT", "Account holder: Alex Rivera",
        "Account number: NG-5530-1187", "Date: 2026-11-20", "",
        "Payment for billing period: Oct 1 - Oct 31, 2026", "Method: Bank transfer", "",
        "#AMOUNT PAID: $86.40 USD", "Thank you for your payment."]),
    ("scan_greenleaf_receipt_copy.png", "Greenleaf Market", [
        "RECEIPT", "Date: 2026-11-03", "Cashier: Sam", "",
        "Oat milk 1L ............ $3.50", "Sourdough loaf ......... $5.25",
        "Free-range eggs ........ $4.80", "Tomatoes 1kg ........... $3.95", "",
        "#TOTAL: $17.50", "Paid by: Visa ending 4242", "Thank you for shopping with us!",
        "", "(scanned copy)"]),
    ("bill_clearwater_utilities.png", "Clearwater Water Utilities", [
        "WATER AND SEWER BILL", "Customer: Alex Rivera",
        "Service address: 14 Maple Court, Fairview", "Statement date: November 12, 2026", "",
        "Water usage: 9,800 gallons", "#TOTAL DUE: $52.15", "#PAYMENT DUE BY: December 18, 2026", "",
        "Questions? Call 555-0142"]),
    ("lease_juniper_flats.pdf", "Residential Lease Agreement", [
        "Landlord: Juniper Flats Property Co.", "Tenant: Alex Rivera",
        "Property: Unit 3B, 14 Maple Court, Fairview", "",
        "Lease start date: March 1, 2026", "#Lease END date: February 28, 2027",
        "Monthly rent: $1,450 due on the 1st", "Security deposit: $1,450", "",
        "Tenant must give 60 days written notice", "before the end date to not renew.", "",
        "Signed: Alex Rivera      Juniper Flats Property Co."]),
    ("lease_juniper_flats_renewal.pdf", "Lease Renewal Offer", [
        "Date: February 1, 2027", "",
        "Landlord: Juniper Flats Property Co.", "Tenant: Alex Rivera",
        "Property: Unit 3B, 14 Maple Court, Fairview", "",
        "Renewal start date: March 1, 2027", "#Renewal END date: February 29, 2028",
        "Monthly rent: $1,520.00 due on the 1st", "Security deposit: $1,450", "",
        "Tenant must give 90 days written notice", "before the end date to not renew.", "",
        "Signed: Alex Rivera, February 1, 2027      Juniper Flats Property Co."]),
    ("contract_brightline_mobile.png", "Brightline Mobile", [
        "PHONE PLAN CONTRACT", "Customer: Alex Rivera", "Plan: Unlimited 5G Plus",
        "Monthly price: $45.00", "",
        "Contract start: August 15, 2026", "#Minimum term: 24 months",
        "Contract ends: August 14, 2028", "Early termination fee: $150", "",
        "Signed: Alex Rivera, August 15, 2026"]),
    ("letter_dr_okafor_clinic.pdf", "Lakeside Family Clinic", [
        "November 8, 2026", "", "Dear Alex Rivera,", "",
        "This is a reminder that your annual check-up", "is scheduled for January 14, 2027 at 9:30 AM.",
        "Please bring your insurance card and arrive", "ten minutes early.", "",
        "Kind regards,", "Dr. Amara Okafor", "Lakeside Family Clinic"]),
    ("letter_maple_court_hoa.png", "Maple Court Residents Association", [
        "October 30, 2026", "", "Dear Resident,", "",
        "The annual residents meeting will be held on", "December 5, 2026 at 6:00 PM in the community room.",
        "Agenda: parking rules, garden budget, new gate code.", "",
        "Sincerely,", "Priya Nair, Secretary"]),
]


def main():
    OUT.mkdir(parents=True, exist_ok=True)
    for name, title, lines in DOCS:
        img = render(title, lines)
        path = OUT / name
        if name.endswith(".pdf"):
            img.save(path, "PDF", resolution=150.0)
        else:
            img.save(path)
        print("wrote", path)


if __name__ == "__main__":
    main()
