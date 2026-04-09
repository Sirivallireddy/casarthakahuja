import asyncio
import json
import re
import sys
import os
import subprocess
from playwright.async_api import async_playwright
import yt_dlp
import whisper

POST_URL = "https://www.instagram.com/reel/DQAeCosCL97/?igsh=MXI4czd5NnFlcG5qOA=="
STATE_FILE = "state.json"
OUTPUT_FILE = "theoutput.json"

master_comments = {}

def parse_ig_json(data):
    """Recursively hunts for comments and grabs parent IDs to track replies."""
    if isinstance(data, dict):
        text = data.get("text")
        user_obj = data.get("user") or data.get("owner") or {}
        username = user_obj.get("username")

        if text and username:
            c_id = data.get("pk") or data.get("id") or f"{username}-{text[:10]}"
            likes = data.get("comment_like_count") or data.get("like_count") or 0
            parent_id = data.get("parent_comment_id")

            if str(c_id) not in master_comments:
                master_comments[str(c_id)] = {
                    "id": str(c_id),
                    "parent_id": str(parent_id) if parent_id else None,
                    "user": username,
                    "likes": likes,
                    "text": text,
                    "replies": [] 
                }

        for value in data.values():
            parse_ig_json(value)
            
    elif isinstance(data, list):
        for item in data:
            parse_ig_json(item)


async def handle_response(response):
    if response.request.resource_type in ["xhr", "fetch"]:
        try:
            url = response.url
            if "graphql" in url or "api" in url or "comments" in url:
                body = await response.text()
                if '"text"' in body and '"username"' in body:
                    json_data = json.loads(body)
                    parse_ig_json(json_data)
        except Exception:
            pass


async def get_post_stats(page):
    try:
        await page.wait_for_timeout(3000) 
        meta_desc = await page.evaluate("""
            () => {
                const tag = document.querySelector('meta[name="description"]') || document.querySelector('meta[property="og:description"]');
                return tag ? tag.content : '';
            }
        """)
        
        likes_match = re.search(r"([\d.,KMBkmb]+)\s*[Ll]ikes?", meta_desc)
        comments_match = re.search(r"([\d.,KMBkmb]+)\s*[Cc]omments?", meta_desc)
        
        total_likes = likes_match.group(1) if likes_match else "Unknown"
        total_comments = comments_match.group(1) if comments_match else "Unknown"
        
        return total_likes, total_comments
    except Exception:
        return "Unknown", "Unknown"


async def get_caption(page):
    """Extracts the Reel caption from the page using multiple selectors and fallbacks."""
    try:
        # 1. Try common UI selectors
        selectors = [
            "h1._aacl._aaco._aacu._aacx._aad7._aade", # Common for single post view
            "span._ap3a._aaco._aacu._aacx._aad7._aade", # Found in Reel view
            "div[role='presentation'] > span:first-child",
            "div._a9zs span" # Newer Reels layout
        ]
        
        for selector in selectors:
            try:
                caption = await page.inner_text(selector, timeout=2000)
                if caption:
                    return caption.strip()
            except:
                continue
                
        # 2. Fallback to Meta Tags
        meta_caption = await page.evaluate("""
            () => {
                const tag = document.querySelector('meta[name="description"]') || 
                            document.querySelector('meta[property="og:description"]');
                return tag ? tag.content : '';
            }
        """)
        
        # Clean up meta caption (often includes "X Likes, Y Comments - ... on Instagram")
        if " - " in meta_caption:
            clean_caption = meta_caption.split(" - ", 1)[1]
            if " on Instagram" in clean_caption:
                clean_caption = clean_caption.split(" on Instagram")[0]
            return clean_caption.strip()
            
        return meta_caption.strip()
    except Exception:
        return ""



def download_audio(url, output_path="temp_audio"):
    """Downloads the audio from the Instagram Reel using yt-dlp."""
    ydl_opts = {
        'format': 'bestaudio/best',
        'postprocessors': [{
            'key': 'FFmpegExtractAudio',
            'preferredcodec': 'wav',
            'preferredquality': '192',
        }],
        'outtmpl': output_path,
        'quiet': True,
        'no_warnings': True,
    }
    with yt_dlp.YoutubeDL(ydl_opts) as ydl:
        ydl.download([url])
    return f"{output_path}.wav"


def transcribe_audio(audio_path):
    """Transcribes the audio file using whisper."""
    try:
        model = whisper.load_model("base")
        result = model.transcribe(audio_path)
        return result["text"].strip()
    except Exception as e:
        print(f"Transcription error: {e}")
        return "Transcription failed."
    finally:
        if os.path.exists(audio_path):
            os.remove(audio_path)


async def get_target_urls(page, target, min_count=50):
    """Navigates and scrapes Reel URLs. If an account is provided, scrolls to find up to `min_count` Reels."""
    if "instagram.com/reel/" in target or "instagram.com/reels/" in target:
        return [target]
    else:
        username = target.strip("@")
        print(f"Searching for Reels from @{username}...")
        await page.goto(f"https://www.instagram.com/{username}/reels/")
        await page.wait_for_timeout(3000)
        
        urls = []
        seen_urls = set()
        scroll_attempts = 0
        max_scrolls = 20  # Prevent infinite loop
        
        while len(urls) < min_count and scroll_attempts < max_scrolls:
            links = await page.locator("a[href*='/reel/']").all()
            for link in links:
                href = await link.get_attribute("href")
                if href and href not in seen_urls:
                    seen_urls.add(href)
                    urls.append(f"https://www.instagram.com{href}")
            
            if len(urls) >= min_count:
                break
                
            print(f"Found {len(urls)} reels so far, scrolling for more...")
            await page.evaluate("window.scrollTo(0, document.body.scrollHeight)")
            await page.wait_for_timeout(2500)
            scroll_attempts += 1
            
        if not urls:
            raise Exception(f"Could not find any Reels for user @{username}")
            
        print(f"Total Reel URLs collected: {min(len(urls), min_count)}")
        return urls[:min_count]


async def ensure_comments_open(page):
    try:
        comment_btn = page.locator("svg[aria-label='Comment']").first
        if await comment_btn.is_visible(timeout=3000):
            await comment_btn.click()
            await page.wait_for_timeout(2000)
    except Exception:
        pass


async def surgical_scroll_and_expand(page):
    """Safely clicks replies using Regex, then falls back to our proven scroll."""
    return await page.evaluate("""
    () => {
        let action = "stagnant";

        // 1. Safe Reply Clicker (Looks for "View X replies" or "View 1 reply")
        const spans = Array.from(document.querySelectorAll('span'));
        const replyBtns = spans.filter(s => s.innerText && s.innerText.match(/View.*repl/i));

        let clicked = false;
        // Only click up to 2 at a time to prevent React crashes
        for (let i = 0; i < Math.min(replyBtns.length, 2); i++) {
            try {
                replyBtns[i].click();
                clicked = true;
            } catch(e) {}
        }

        if (clicked) {
            return "clicked_replies";
        }

        // 2. Proven Surgical Scroll
        const textBlocks = Array.from(document.querySelectorAll('[dir="auto"]'));
        if (textBlocks.length > 0) {
            const lastComment = textBlocks[textBlocks.length - 1];
            lastComment.scrollIntoView({ behavior: 'smooth', block: 'end' });
            
            let parent = lastComment.parentElement;
            while (parent && parent !== document.body && parent !== document.documentElement) {
                const style = window.getComputedStyle(parent);
                if (style.overflowY === 'auto' || style.overflowY === 'scroll') {
                    parent.scrollBy(0, 1500);
                    action = "scrolled_down";
                    break;
                }
                parent = parent.parentElement;
            }
        }
        return action;
    }
    """)


async def main(target_input):
    async with async_playwright() as p:
        print("Launching browser...")
        browser = await p.chromium.launch(headless=False)
        context = await browser.new_context(
            storage_state=STATE_FILE,
            viewport={'width': 1280, 'height': 800} 
        )
        page = await context.new_page()

        page.on("response", handle_response)

        print("Navigating to Instagram...")
        await page.goto("https://www.instagram.com/")
        await page.wait_for_timeout(3000)

        # Get the list of Target URLs
        urls_to_scrape = await get_target_urls(page, target_input, min_count=50)
        
        all_reels_data = []

        try:
            for idx, post_url in enumerate(urls_to_scrape):
                print(f"\n=======================================================")
                print(f"🚀 SCRAPING REEL {idx+1}/{len(urls_to_scrape)}: {post_url}")
                print(f"=======================================================")
                
                # Reset global comments for each new Reel
                master_comments.clear()
                
                await page.goto(post_url, timeout=60000)
                await page.wait_for_timeout(2000)
                
                print("Extracting caption...")
                caption = await get_caption(page)
                
                print("Downloading audio and transcribing (this may take a minute)...")
                try:
                    audio_filename = f"temp_audio_{idx}"
                    audio_file = download_audio(post_url, output_path=audio_filename)
                    transcription = transcribe_audio(audio_file)
                except Exception as e:
                    print(f"Transcription failed: {e}")
                    transcription = "Not available."
                
                total_likes, total_comments = await get_post_stats(page)
                print(f"\n📊 POST STATS: {total_likes} Likes | {total_comments} Comments\n")
        
                await ensure_comments_open(page)
        
                print("🚀 Starting Surgical Scroll & Reply Expansion Engine...")
                print("⚠️  PRESS 'CTRL + C' IN THIS TERMINAL AT ANY TIME TO STOP AND SAVE SCRAPED DATA ⚠️\n")
                
                MAX_SCROLLS = 150 # Reduced to 150 per reel when bulk scraping
                last_count = 0
                stagnant_loops = 0
        
                for i in range(MAX_SCROLLS):
                    action = await surgical_scroll_and_expand(page)
                    
                    # Dynamic Wait Times
                    if action == "clicked_replies":
                        print(f"Loop {i+1}: 🔽 Expanding replies...")
                        await page.wait_for_timeout(2000)
                    elif action == "scrolled_down":
                        print(f"Loop {i+1}: 📜 Scrolling down...")
                        await page.wait_for_timeout(3000)
                    else:
                        await page.wait_for_timeout(1000)
                    
                    current_count = len(master_comments)
                    print(f"   -> Intercepted {current_count - last_count} new packets. Total: {current_count}")
                    
                    # Only increment stagnation if we actually scrolled and got nothing
                    if action == "scrolled_down" or action == "stagnant":
                        if current_count == last_count:
                            stagnant_loops += 1
                            if stagnant_loops >= 5: # Break earlier if stagnant
                                print("Hit the bottom of the API! Stopping.")
                                break
                        else:
                            stagnant_loops = 0
                            
                    last_count = current_count

                print(f"\n✅ Finished scraped comments for Reel {idx+1}. Building comment tree...")
                
                final_tree = []
                for c_id, c_data in master_comments.items():
                    parent_id = c_data["parent_id"]
                    
                    clean_data = {
                        "user": c_data["user"],
                        "likes": c_data["likes"],
                        "text": c_data["text"],
                        "replies": c_data["replies"]
                    }
    
                    if parent_id and parent_id in master_comments:
                        master_comments[parent_id]["replies"].append(clean_data)
                    elif not parent_id:
                        final_tree.append(clean_data)
                    else:
                        final_tree.append(clean_data)

                # Store this reel's data
                reel_payload = {
                    "post_url": post_url,
                    "caption": caption,
                    "transcription": transcription,
                    "total_post_likes": total_likes,
                    "total_post_comments": total_comments,
                    "scraped_count": len(master_comments),
                    "comments": final_tree
                }
                all_reels_data.append(reel_payload)
                
                # Save partial data after every reel so we don't lose progress!
                with open(OUTPUT_FILE, "w", encoding="utf-8") as f:
                    json.dump(all_reels_data, f, indent=2, ensure_ascii=False)
                    
        except (KeyboardInterrupt, asyncio.CancelledError):
            print("\n\n🛑 KEYBOARD INTERRUPT DETECTED! Stopping browser immediately...")
        finally:
            print(f"\n💾 FINAL SAVE: Exporting {len(all_reels_data)} reels to {OUTPUT_FILE}...")
            # Save the final structured output array
            with open(OUTPUT_FILE, "w", encoding="utf-8") as f:
                json.dump(all_reels_data, f, indent=2, ensure_ascii=False)
            
            print(f"✅ Data successfully secured to {OUTPUT_FILE}!")
            await browser.close()

if __name__ == "__main__":
    print("\n--- Instagram Native Scraper (Enhanced) ---")
    user_target = input("👉 Enter Reel URL or Account name: ").strip()
    if not user_target:
        print(f"No input provided. Using default: {POST_URL}")
        user_target = POST_URL

    try:
        asyncio.run(main(user_target))
    except KeyboardInterrupt:
        print("\nProcess fully exited.")
        sys.exit(0)