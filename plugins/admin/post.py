import asyncio
import math
import os
import re
from asyncio import create_subprocess_shell, subprocess
from dataclasses import dataclass
from typing import List, Optional, Tuple, TYPE_CHECKING, Union

import aiofiles
from arkowrapper import ArkoWrapper
from bs4 import BeautifulSoup
from httpx import Timeout
from telegram import (
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    InputMediaPhoto,
    ReplyKeyboardMarkup,
    ReplyKeyboardRemove,
    InputMediaDocument,
    InputMediaVideo,
)
from telegram.constants import MessageLimit, ParseMode
from telegram.error import BadRequest
from telegram.ext import ConversationHandler, filters
from telegram.helpers import escape_markdown

from core.config import config
from core.plugin import Plugin, conversation, handler
from gram_core.basemodel import Settings, SettingsConfigDict
from gram_core.dependence.redisdb import RedisDB
from gram_core.plugin import job
from gram_core.services.groups.services import GroupService
from metadata.post_tags import POST_TAGS
from modules.apihelper.client.components.hoyolab import Hoyolab
from modules.apihelper.client.components.hyperion import Hyperion, HyperionBase
from modules.apihelper.error import APIHelperException
from modules.apihelper.models.genshin.hyperion import ArtworkImage, PostTypeEnum
from modules.errorpush import SentryClient
from utils.helpers import cache_dir, sha1
from utils.log import logger

if TYPE_CHECKING:
    from bs4 import Tag
    from telegram import Update, Message, Video
    from telegram.ext import ContextTypes

    from modules.apihelper.models.genshin.hyperion import PostInfo, PostRecommend


@dataclass
class FetchedPostData:
    """fetch_post_data 返回值封装"""

    post_info: "PostInfo"
    post_images: List["ArtworkImage"]
    post_text: str
    post_tags: List[str]
    post_text_caption: str
    url: str


class PostHandlerData:
    def __init__(self):
        self.post_text: str = ""
        self.post_images: Optional[List["ArtworkImage"]] = None
        self.delete_photo: Optional[List[int]] = []
        self.channel_id: int = -1
        self.tags: Optional[List[str]] = []


class PostConfig(Settings):
    """文章推送配置"""

    chat_id: Optional[int] = 0
    chat_ids: List[int] = []
    auto: Optional[bool] = False

    model_config = SettingsConfigDict(env_prefix="post_")


CHECK_POST, SEND_POST, CHECK_COMMAND, GTE_DELETE_PHOTO = range(10900, 10904)
GET_POST_CHANNEL, GET_TAGS, GET_TEXT, GET_VIDEO = range(10904, 10908)
# 拉取失败后的重试间隔（秒），累计尝试次数为 len(FETCH_RETRY_DELAYS) + 1
FETCH_RETRY_DELAYS = (10, 30)
post_config = PostConfig()


class Post(Plugin.Conversation):
    """文章推送"""

    MENU_KEYBOARD = ReplyKeyboardMarkup(
        [["推送频道", "添加TAG"], ["编辑文字", "删除图片"], ["添加视频", "退出"]], True, True
    )

    def __init__(self, redis: RedisDB, group_service: GroupService):
        self.gids = [2]
        self.ffmpeg_enable = False
        self.cache_dir = cache_dir
        self.cache = redis.client
        self.cache_key = "plugin:post:pushed"
        self.group_service = group_service
        self.send_lock = asyncio.Lock()  # 添加锁对象，确保 send_post_images 函数无法并发执行

    def get_cache_key(self, bbs_type: "PostTypeEnum") -> str:
        return f"{self.cache_key}:{bbs_type.value}"

    async def is_posted(self, bbs_type: "PostTypeEnum", post_id: int) -> bool:
        key = self.get_cache_key(bbs_type)
        return await self.cache.sismember(key, post_id)

    async def set_posted(self, bbs_type: "PostTypeEnum", post_id: int) -> bool:
        key = self.get_cache_key(bbs_type)
        return await self.cache.sadd(key, post_id)

    async def is_posted_empty(self, bbs_type: "PostTypeEnum") -> bool:
        key = self.get_cache_key(bbs_type)
        return await self.cache.scard(key) == 0

    @staticmethod
    def get_bbs_client(bbs_type: "PostTypeEnum") -> "HyperionBase":
        class_type = Hyperion if bbs_type == PostTypeEnum.CN else Hoyolab
        return class_type(
            timeout=Timeout(
                connect=config.connect_timeout,
                read=config.read_timeout,
                write=config.write_timeout,
                pool=config.pool_timeout,
            )
        )

    async def initialize(self):
        if config.channels and len(config.channels) > 0:
            logger.success("文章定时推送处理已经开启")
        output, _ = await self.execute("ffmpeg -version")
        if "ffmpeg version" in output:
            self.ffmpeg_enable = True
            logger.info("检测到 ffmpeg 可用 已经启动编码转换")
            logger.debug("ffmpeg version info\n%s", output)
        else:
            logger.warning("ffmpeg 不可用 已经禁用编码转换")

    @job.run_cron(cron="*/2 6-20 * * *", name="post_task.busy")
    @job.run_cron(cron="*/30 21-23,0-5 * * *", name="post_task.idle")
    @SentryClient.monitor(monitor_slug="PostTaskJob")
    async def task_all(self, context: "ContextTypes.DEFAULT_TYPE"):
        if not config.channels or len(config.channels) <= 0:
            return
        tasks = [self.task(context, PostTypeEnum.CN), self.task(context, PostTypeEnum.OS)]
        await asyncio.gather(*tasks)

    async def task(self, context: "ContextTypes.DEFAULT_TYPE", post_type: "PostTypeEnum"):
        bbs = self.get_bbs_client(post_type)

        # 请求推荐POST列表并处理
        official_recommended_posts = []
        try:
            for gid in self.gids:
                official_recommended_posts.extend(await bbs.get_official_recommended_posts(gid))
            await bbs.close()
        except APIHelperException as exc:
            logger.error("获取首页推荐信息失败 %s", str(exc))
            return

        # 判断是否为空
        if not official_recommended_posts:
            return
        if await self.is_posted_empty(post_type):
            for post in official_recommended_posts:
                await self.set_posted(post_type, post.post_id)
            return

        # 筛选出新推送的文章
        new_post_id_list = [
            post for post in official_recommended_posts if not await self.is_posted(post_type, post.post_id)
        ]
        if not new_post_id_list:
            return

        await self.task_send_message(context, new_post_id_list, post_type)

    async def task_send_message(
        self, context: "ContextTypes.DEFAULT_TYPE", new_post_id_list: list["PostRecommend"], post_type: "PostTypeEnum"
    ):
        chat_ids = post_config.chat_ids or post_config.chat_id or config.owner
        if not isinstance(chat_ids, list):
            chat_ids = [chat_ids]

        for post in new_post_id_list:
            post_id, gids = post.post_id, post.gids
            type_name = post.type_enum.value
            buttons = [
                [
                    InlineKeyboardButton("确认", callback_data=f"post_admin|confirm|{type_name}|{post_id}"),
                    InlineKeyboardButton("取消", callback_data=f"post_admin|cancel|{type_name}|{post_id}"),
                ]
            ]
            url = post.get_fix_url()
            tag = f"#{post.short_name} #{post_type.value} #{post.short_name}_{post_type.value}"
            text = f"发现官网推荐文章 <a href='{url}'>{post.subject}</a>\n是否开始处理 {tag}"

            # 1. 发送通知给管理员（手动推送选项）
            for chat_id in chat_ids:
                try:
                    await context.bot.send_message(
                        chat_id,
                        text,
                        parse_mode=ParseMode.HTML,
                        reply_markup=InlineKeyboardMarkup(buttons),
                    )
                except BadRequest as exc:
                    logger.error("发送消息失败 %s", exc.message)

            if post_type is PostTypeEnum.CN and post_config.auto:
                # 2. 自动推送逻辑
                logger.info("检测到新文章，准备执行自动推送 post_id[%s] post_type[%s]", post_id, post_type)
                auto_push_success = await self.auto_send_post(post_id, post_type)

                # 3. 标记为已推送
                await self.set_posted(post_type, post_id)
                if not auto_push_success:
                    logger.warning("自动推送失败，但仍标记为已推送 post_id[%s]", post_id)
                    # 发送错误通知给管理员
                    error_text = f"自动推送失败\n文章ID: {post_id}\n文章类型: {post_type.value}\n文章标题: {post.subject}\n请检查日志获取详细错误信息 #error"
                    for chat_id in chat_ids:
                        try:
                            await context.bot.send_message(chat_id, error_text)
                            logger.info("已向管理员发送自动推送失败通知 post_id[%s]", post_id)
                        except BadRequest as exc:
                            logger.error("发送自动推送失败通知失败 %s", exc.message)
            else:
                await self.set_posted(post_type, post_id)

    @staticmethod
    def parse_post_text(soup: BeautifulSoup, post_subject: str) -> Tuple[str, bool]:
        def parse_tag(_tag: "Tag") -> str:
            if _tag.name == "a":
                href = _tag.get("href")
                if href and href.startswith("/"):
                    href = f"https://www.miyoushe.com{href}"
                if href and href.startswith("http"):
                    return f"[{escape_markdown(_tag.get_text(), version=2)}]({href})"
            return escape_markdown(_tag.get_text(), version=2)

        post_text = f"*{escape_markdown(post_subject, version=2)}*\n\n"
        start = True
        too_long = False
        if post_p := soup.find_all("p"):
            try:
                for p in post_p:
                    t = p.get_text()
                    if not t and start:
                        continue
                    start = False
                    for tag in p.contents:
                        post_text_ = post_text + parse_tag(tag)
                        if len(post_text_) >= (MessageLimit.CAPTION_LENGTH - 55):
                            raise RecursionError
                        post_text = post_text_
                    post_text += "\n"
            except RecursionError:
                too_long = True
        else:
            post_text += f"{escape_markdown(soup.get_text(), version=2)}\n"
        post_text = re.sub(r"\n{3,}", "\n\n", post_text).strip()
        return post_text, too_long

    @staticmethod
    def safe_cut(text: str, length: int) -> str:
        text = text[:length]
        right_pattern = r"\[.*?\]\(.*?\)"
        error_pattern = r"\[.*?\]"
        right_length = re.findall(right_pattern, text)
        error_length = re.findall(error_pattern, text)
        if right_length == error_length:
            return text
        error_index = text.rindex(error_length[-1])
        return text[:error_index]

    @staticmethod
    def input_media(
        media: "ArtworkImage", *args, **kwargs
    ) -> Union[None, InputMediaDocument, InputMediaPhoto, InputMediaVideo]:
        if media.art_id == 114514:
            doc = InputMediaVideo(media.file_name, *args, **kwargs)
            doc._frozen = False
            return doc
        file_extension = media.file_extension
        filename = media.file_name
        doc = None
        if file_extension is not None:
            if file_extension in {"jpg", "jpeg", "png", "webp"}:
                doc = InputMediaPhoto(media.data, *args, **kwargs)
            if file_extension in {"gif", "mp4", "mov", "avi", "mkv", "webm", "flv"}:
                doc = InputMediaVideo(media.data, filename=filename, *args, **kwargs)
        if not doc:
            doc = InputMediaDocument(media.data, *args, **kwargs)
        doc._frozen = False
        return doc

    @staticmethod
    async def execute(command: str) -> Tuple[str, int]:
        process = await create_subprocess_shell(
            command, stdout=subprocess.PIPE, stderr=subprocess.PIPE, stdin=subprocess.PIPE
        )
        stdout, stderr = await process.communicate()
        try:
            result = str(stdout.decode().strip()) + str(stderr.decode().strip())
        except UnicodeDecodeError:
            result = str(stdout.decode("gbk").strip()) + str(stderr.decode("gbk").strip())
        return result, process.returncode

    @staticmethod
    def get_ffmpeg_command(input_file: str, output_file: str):
        return (
            f'ffmpeg -i "{input_file}" '
            f'-c:v libx264 -crf 20 -vf "fps=30,format=yuv420p,'
            f'scale=trunc(iw/2)*2:trunc(ih/2)*2" -y "{output_file}"'
        )

    async def gif_to_mp4(self, media: "List[ArtworkImage]"):
        if self.ffmpeg_enable:
            for i in media:
                if i.file_extension == "gif":
                    file_path = os.path.join(self.cache_dir, i.file_name)
                    file_name, _ = os.path.splitext(i.file_name)
                    output_file = file_name + ".mp4"
                    output_path = os.path.join(self.cache_dir, output_file)
                    if os.path.exists(output_path):
                        async with aiofiles.open(output_path, mode="rb") as f:
                            i.data = await f.read()
                        i.file_name = output_file
                        i.file_extension = "mp4"
                        continue
                    async with aiofiles.open(file_path, mode="wb") as f:
                        await f.write(i.data)
                    temp_file = sha1(file_name) + ".mp4"
                    temp_path = os.path.join(self.cache_dir, temp_file)
                    command = self.get_ffmpeg_command(file_path, temp_path)
                    result, return_code = await self.execute(command)
                    if return_code == 0:
                        if os.path.exists(temp_path):
                            logger.debug("ffmpeg 执行成功\n%s", result)
                            os.rename(temp_path, output_path)
                            async with aiofiles.open(output_path, mode="rb") as f:
                                i.data = await f.read()
                                i.file_name = output_file
                                i.file_extension = "mp4"
                        else:
                            logger.error(
                                "输出文件不存在！可能是 ffmpeg 命令执行失败！\n"
                                "file_path[%s]\noutput_path[%s]\ntemp_file[%s]\nffmpeg result[%s]",
                                file_path,
                                output_path,
                                temp_path,
                                result,
                            )
                    else:
                        logger.error("ffmpeg 执行失败\n%s", result)
        return media

    @conversation.entry_point
    @handler.callback_query(pattern=r"^post_admin\|", block=False)
    async def callback_query_start(self, update: "Update", context: "ContextTypes.DEFAULT_TYPE") -> int:
        post_handler_data = context.chat_data.get("post_handler_data")
        if post_handler_data is None:
            post_handler_data = PostHandlerData()
            context.chat_data["post_handler_data"] = post_handler_data
        callback_query = update.callback_query
        user = callback_query.from_user
        message = callback_query.message
        logger.info("用户 %s[%s] POST命令请求", user.full_name, user.id)

        async def get_post_admin_callback(callback_query_data: str) -> Tuple[str, PostTypeEnum, int]:
            _data = callback_query_data.split("|")
            _result = _data[1]
            _post_type = PostTypeEnum(_data[2])
            _post_id = int(_data[3])
            logger.debug(
                "callback_query_data函数返回 result[%s] _post_type[%s] post_id[%s]", _result, _post_type, _post_id
            )
            return _result, _post_type, _post_id

        result, post_type, post_id = await get_post_admin_callback(callback_query.data)

        if result == "cancel":
            await message.reply_text("操作已经取消")
            await message.delete()
        elif result == "confirm":
            reply_text = await message.reply_text("正在处理")
            status = await self.send_post_info(post_handler_data, message, post_id, post_type)
            await reply_text.delete()
            return status

        return ConversationHandler.END

    @conversation.entry_point
    @handler.command(command="post", block=False, admin=True)
    async def command_start(self, update: "Update", context: "ContextTypes.DEFAULT_TYPE") -> int:
        user = update.effective_user
        message = update.effective_message
        logger.info("用户 %s[%s] POST命令请求", user.full_name, user.id)
        post_handler_data = context.chat_data.get("post_handler_data")
        if post_handler_data is None:
            post_handler_data = PostHandlerData()
            context.chat_data["post_handler_data"] = post_handler_data
        text = f"✿✿ヽ（°▽°）ノ✿ 你好！ {user.username} ，\n" "只需复制URL回复即可 \n" "退出投稿只需回复退出"
        reply_keyboard = [["退出"]]
        await message.reply_text(text, reply_markup=ReplyKeyboardMarkup(reply_keyboard, True, True))
        return CHECK_POST

    @conversation.state(state=CHECK_POST)
    @handler.message(filters=filters.TEXT & ~filters.COMMAND, block=False)
    async def check_post(self, update: "Update", context: "ContextTypes.DEFAULT_TYPE") -> int:
        post_handler_data: PostHandlerData = context.chat_data.get("post_handler_data")
        message = update.effective_message
        if message.text == "退出":
            await message.reply_text("退出投稿", reply_markup=ReplyKeyboardRemove())
            return ConversationHandler.END

        post_id, post_type = Hyperion.extract_post_id(update.message.text)
        if post_id == -1:
            await message.reply_text("获取作品ID错误，请检查连接是否合法", reply_markup=ReplyKeyboardRemove())
            return ConversationHandler.END
        return await self.send_post_info(post_handler_data, message, post_id, post_type)

    @staticmethod
    def get_tags_by_subject(post_subject: str) -> List[str]:
        """根据文章标题预设规则设置标签"""
        tags = []
        for tag, patterns in POST_TAGS.items():
            for pattern in patterns:
                if re.search(pattern, post_subject):
                    tags.append(tag)
                    break
        return tags

    @staticmethod
    async def fetch_with_retry(func, *args, desc: str = "数据", **kwargs):
        """带重试的拉取封装，自动推送与手动推送共用。

        失败后依次等待 10 秒、30 秒重试，累计失败 3 次后抛出最后一次异常。
        """
        max_attempts = len(FETCH_RETRY_DELAYS) + 1
        last_exc: Optional[Exception] = None
        for attempt in range(1, max_attempts + 1):
            try:
                return await func(*args, **kwargs)
            except Exception as exc:  # 需要覆盖网络/解析等多类失败
                last_exc = exc
                logger.warning("%s拉取失败 第[%s/%s]次 原因[%s]", desc, attempt, max_attempts, repr(exc))
                if attempt < max_attempts:
                    delay = FETCH_RETRY_DELAYS[attempt - 1]
                    logger.info("%s将在 %s 秒后进行第[%s/%s]次重试", desc, delay, attempt + 1, max_attempts)
                    await asyncio.sleep(delay)
        logger.error("%s拉取失败，已累计失败 %s 次，放弃重试", desc, max_attempts, exc_info=last_exc)
        if last_exc is not None:
            raise last_exc

    async def fetch_post_data(self, post_id: int, post_type: "PostTypeEnum") -> FetchedPostData:
        """获取文章数据的核心函数，可被自动推送和手动推送共用"""
        bbs = self.get_bbs_client(post_type)
        try:
            post_info = await self.fetch_with_retry(
                bbs.get_post_info, self.gids[0], post_id, desc=f"文章信息 post_id[{post_id}]"
            )
            post_images = await self.fetch_with_retry(
                bbs.get_images_by_post_id, self.gids[0], post_id, desc=f"文章图片 post_id[{post_id}]"
            )
        finally:
            await bbs.close()
        post_images = await self.gif_to_mp4(post_images)
        if video_urls := post_info.video_urls:
            video_files = await self.prepare_video_file(video_urls)
            video_images: List[ArtworkImage] = [
                ArtworkImage(art_id=114514, file_name=video.file_id) for video in video_files
            ]
            post_images = video_images + post_images
        post_data = post_info["post"]["post"]
        post_subject = post_data["subject"]
        post_tags = self.get_tags_by_subject(post_subject)
        post_soup = BeautifulSoup(post_info.content, features="html.parser")
        post_text, too_long = self.parse_post_text(post_soup, post_subject)
        url = post_info.get_url()
        max_len = MessageLimit.CAPTION_LENGTH - 100
        if too_long or len(post_text) >= max_len:
            post_text = self.safe_cut(post_text, max_len)
        post_text += f"\n\n[source]({url})"
        post_text_caption = post_text + escape_markdown("".join([f" #{tag}" for tag in post_tags]), version=2)
        return FetchedPostData(
            post_info=post_info,
            post_images=post_images,
            post_text=post_text,
            post_tags=post_tags,
            post_text_caption=post_text_caption,
            url=url,
        )

    async def prepare_video_file(self, video_urls: List[str]) -> List["Video"]:
        """处理 post_info.video_urls，将每个视频 URL 通过 bot 发送到 channels_helper 频道，
        将 telegram 返回的 file_id 作为列表返回，用于后续发送。

        如果 channels_helper 未配置或发送失败，返回空列表。
        """
        if not video_urls:
            return []
        if not config.channels_helper:
            logger.warning("未配置 channels_helper，无法预处理视频文件")
            return []
        bot = self.application.bot
        file_ids: List["Video"] = []
        for url in video_urls:
            try:
                message = await bot.send_video(config.channels_helper, video=url)
            except BadRequest as exc:
                logger.error("发送视频到 channels_helper 失败 url[%s] %s", url, exc.message)
                continue
            except Exception as exc:
                logger.error("发送视频到 channels_helper 发生未知错误 url[%s]", url, exc_info=exc)
                continue
            video = message.video
            if video is None:
                logger.error("发送视频到 channels_helper 成功但未获取到 file url[%s]", url)
                continue
            file_ids.append(video)
        return file_ids

    async def send_post_info(
        self, post_handler_data: PostHandlerData, message: "Message", post_id: int, post_type: "PostTypeEnum"
    ) -> int:
        """手动推送流程"""
        fetched = await self.fetch_post_data(post_id, post_type)
        post_info = fetched.post_info
        post_images = fetched.post_images
        post_text = fetched.post_text
        post_tags = fetched.post_tags
        post_text_caption = fetched.post_text_caption
        if post_info.video_urls:
            await message.reply_text("检测到视频，需要单独下载，视频链接：" + "\n".join(post_info.video_urls))
        try:
            await self.send_post_images(
                message.chat_id,
                message.message_id,
                post_images,
                post_text_caption,
            )
        except BadRequest as exc:
            await message.reply_text(f"发送图片时发生错误 {exc.message}", reply_markup=ReplyKeyboardRemove())
            logger.error("Post模块发送图片时发生错误 %s", exc.message)
            return ConversationHandler.END
        except TypeError as exc:
            await message.reply_text("发送图片时发生错误，错误信息已经写到日记", reply_markup=ReplyKeyboardRemove())
            logger.error("Post模块发送图片时发生错误", exc_info=exc)
            return ConversationHandler.END
        post_handler_data.post_text = post_text
        post_handler_data.post_images = post_images
        post_handler_data.delete_photo = []
        post_handler_data.tags = post_tags
        post_handler_data.channel_id = -1
        await message.reply_text("请选择你的操作", reply_markup=self.MENU_KEYBOARD)
        return CHECK_COMMAND

    async def send_post_images(
        self,
        chat_id: int,
        reply_id: Optional[int],
        post_images: list,
        post_text_caption: str,
    ):
        bot = self.application.bot
        async with self.send_lock:  # 使用锁确保函数无法并发执行
            if len(post_images) > 1:
                media = [self.input_media(img_info) for img_info in post_images if not img_info.is_error]
                index = (math.ceil(len(media) / 10) - 1) * 10
                media[index].caption = post_text_caption
                media[index].parse_mode = ParseMode.MARKDOWN_V2
                for group in ArkoWrapper(media).group(10):  # 每 10 张图片分一个组
                    await bot.send_media_group(
                        chat_id,
                        list(group),
                        write_timeout=len(group) * 10,
                        reply_to_message_id=reply_id,
                    )
            elif len(post_images) == 1:
                image = post_images[0]
                if image.is_video:
                    await bot.send_video(
                        chat_id,
                        image.data,
                        caption=post_text_caption,
                        parse_mode=ParseMode.MARKDOWN_V2,
                        reply_to_message_id=reply_id,
                    )
                elif image.is_gif:
                    await bot.send_animation(
                        chat_id,
                        image.data,
                        caption=post_text_caption,
                        parse_mode=ParseMode.MARKDOWN_V2,
                        reply_to_message_id=reply_id,
                    )
                else:
                    await bot.send_photo(
                        chat_id,
                        image.data,
                        caption=post_text_caption,
                        parse_mode=ParseMode.MARKDOWN_V2,
                        reply_to_message_id=reply_id,
                    )
            else:
                await bot.send_message(
                    chat_id,
                    post_text_caption,
                    parse_mode=ParseMode.MARKDOWN_V2,
                    reply_to_message_id=reply_id,
                )

    @staticmethod
    def get_channel_id_by_post_text(fetched: FetchedPostData) -> int:
        if not config.channels:
            return 0
        post_user_id = fetched.post_info.user_uid
        post_text = fetched.post_text + fetched.post_info.user_nickname
        channel_id = config.channels[0]
        if len(config.channels) > 1:
            if "千星奇域" in post_text or "千星商城" in post_text or post_user_id == 378227958:
                channel_id = config.channels[1]
        return channel_id

    async def get_chat_username(self, chat_id: int) -> str:
        group = await self.group_service.get_group_by_id(chat_id)
        if group and group.username:
            return group.username
        try:
            chat = await self.application.bot.get_chat(chat_id)
        except Exception as exc:
            logger.error("获取频道信息失败 %s", str(exc))
            return ""
        return chat.username

    async def auto_send_post(self, post_id: int, post_type: "PostTypeEnum") -> bool:
        """自动推送流程"""
        try:
            # 1. 获取文章数据
            fetched = await self.fetch_post_data(post_id, post_type)

            # 2. 自动选择频道
            channel_id = self.get_channel_id_by_post_text(fetched)
            channel_name = await self.get_chat_username(channel_id)

            # 3. 准备推送内容
            post_text_final = fetched.post_text + f" @{escape_markdown(channel_name, version=2)}"
            for tag in fetched.post_tags:
                post_text_final += f" \#{tag}"

            # 4. 执行推送
            await self.send_post_images(channel_id, None, fetched.post_images, post_text_final)
            logger.info("自动推送文章成功 post_id[%s]", post_id)
            return True
        except BadRequest as exc:
            logger.error("自动推送时发送图片发生错误 %s", exc.message)
            return False
        except Exception as exc:
            logger.error("自动推送文章时发生错误", exc_info=exc)
            return False

    @conversation.state(state=CHECK_COMMAND)
    @handler.message(filters=filters.TEXT & ~filters.COMMAND, block=False)
    async def check_command(self, update: "Update", context: "ContextTypes.DEFAULT_TYPE") -> int:
        message = update.effective_message
        if message.text == "退出":
            await message.reply_text("退出任务", reply_markup=ReplyKeyboardRemove())
            return ConversationHandler.END
        if message.text == "推送频道":
            return await self.get_channel(update, context)
        if message.text == "添加TAG":
            return await self.add_tags(update, context)
        if message.text == "编辑文字":
            return await self.edit_text(update, context)
        if message.text == "删除图片":
            return await self.delete_photo(update, context)
        if message.text == "添加视频":
            return await self.add_video(update, context)
        return ConversationHandler.END

    @staticmethod
    async def delete_photo(update: "Update", context: "ContextTypes.DEFAULT_TYPE") -> int:
        post_handler_data: PostHandlerData = context.chat_data.get("post_handler_data")
        photo_len = len(post_handler_data.post_images)
        message = update.effective_message
        await message.reply_text(
            "请回复你要删除的图片的序列，从1开始，如果删除多张图片回复的序列请以空格作为分隔符，"
            f"当前一共有 {photo_len} 张图片"
        )
        return GTE_DELETE_PHOTO

    @conversation.state(state=GTE_DELETE_PHOTO)
    @handler.message(filters=filters.TEXT & ~filters.COMMAND, block=False)
    async def get_delete_photo(self, update: "Update", context: "ContextTypes.DEFAULT_TYPE") -> int:
        post_handler_data: PostHandlerData = context.chat_data.get("post_handler_data")
        photo_len = len(post_handler_data.post_images)
        message = update.effective_message
        args = message.text.split(" ")
        index: List[int] = []
        try:
            for temp in args:
                if int(temp) > photo_len:
                    raise ValueError
                index.append(int(temp))
        except ValueError:
            await message.reply_text("数据不合法，请重新操作")
            return GTE_DELETE_PHOTO
        post_handler_data.delete_photo = index
        await message.reply_text("删除成功")
        await message.reply_text("请选择你的操作", reply_markup=self.MENU_KEYBOARD)
        return CHECK_COMMAND

    async def get_channel(self, update: "Update", _: "ContextTypes.DEFAULT_TYPE") -> int:
        message = update.effective_message
        reply_keyboard = []
        try:
            for channel_id in config.channels:
                username = await self.get_chat_username(chat_id=channel_id)
                reply_keyboard.append([f"{username}"])
        except KeyError as error:
            logger.error("从配置文件获取频道信息发生错误，退出任务", exc_info=error)
            await message.reply_text("从配置文件获取频道信息发生错误，退出任务", reply_markup=ReplyKeyboardRemove())
            return ConversationHandler.END
        await message.reply_text("请选择你要推送的频道", reply_markup=ReplyKeyboardMarkup(reply_keyboard, True, True))
        return GET_POST_CHANNEL

    @conversation.state(state=GET_POST_CHANNEL)
    @handler.message(filters=filters.TEXT & ~filters.COMMAND, block=False)
    async def get_post_channel(self, update: "Update", context: "ContextTypes.DEFAULT_TYPE") -> int:
        post_handler_data: PostHandlerData = context.chat_data.get("post_handler_data")
        message = update.effective_message
        channel_id = -1
        try:
            for channel_chat_id in config.channels:
                username = await self.get_chat_username(chat_id=channel_chat_id)
                if message.text == username:
                    channel_id = channel_chat_id
        except KeyError as exc:
            logger.error("从配置文件获取频道信息发生错误，退出任务", exc_info=exc)
            logger.exception(exc)
            await message.reply_text("从配置文件获取频道信息发生错误，退出任务", reply_markup=ReplyKeyboardRemove())
            return ConversationHandler.END
        if channel_id == -1:
            await message.reply_text("获取频道信息失败，请检查你输入的内容是否正确", reply_markup=ReplyKeyboardRemove())
            return ConversationHandler.END
        post_handler_data.channel_id = channel_id
        reply_keyboard = [["确认", "退出"]]
        await message.reply_text("请核对你修改的信息", reply_markup=ReplyKeyboardMarkup(reply_keyboard, True, True))
        return SEND_POST

    @staticmethod
    async def add_tags(update: "Update", _: "ContextTypes.DEFAULT_TYPE") -> int:
        message = update.effective_message
        await message.reply_text(
            "请回复添加的tag名称，如果要添加多个tag请以空格作为分隔符，不用添加 # 作为开头，推送时程序会自动添加"
        )
        return GET_TAGS

    @conversation.state(state=GET_TAGS)
    @handler.message(filters=filters.TEXT & ~filters.COMMAND, block=False)
    async def get_tags(self, update: "Update", context: "ContextTypes.DEFAULT_TYPE") -> int:
        post_handler_data: PostHandlerData = context.chat_data.get("post_handler_data")
        message = update.effective_message
        args = message.text.split(" ")
        post_handler_data.tags = args
        await message.reply_text("添加成功")
        await message.reply_text("请选择你的操作", reply_markup=self.MENU_KEYBOARD)
        return CHECK_COMMAND

    @staticmethod
    async def edit_text(update: "Update", _: "ContextTypes.DEFAULT_TYPE") -> int:
        message = update.effective_message
        await message.reply_text("请回复替换的文本")
        return GET_TEXT

    @conversation.state(state=GET_TEXT)
    @handler.message(filters=filters.TEXT & ~filters.COMMAND, block=False)
    async def get_edit_text(self, update: "Update", context: "ContextTypes.DEFAULT_TYPE") -> int:
        post_handler_data: PostHandlerData = context.chat_data.get("post_handler_data")
        message = update.effective_message
        post_handler_data.post_text = message.text_markdown_v2
        await message.reply_text("替换成功")
        await message.reply_text("请选择你的操作", reply_markup=self.MENU_KEYBOARD)
        return CHECK_COMMAND

    @staticmethod
    async def add_video(update: "Update", _: "ContextTypes.DEFAULT_TYPE") -> int:
        message = update.effective_message
        await message.reply_text("请回复添加的视频")
        return GET_VIDEO

    @conversation.state(state=GET_VIDEO)
    @handler.message(filters=filters.VIDEO & ~filters.COMMAND, block=False)
    async def get_add_video(self, update: "Update", context: "ContextTypes.DEFAULT_TYPE") -> int:
        post_handler_data: PostHandlerData = context.chat_data.get("post_handler_data")
        message = update.effective_message
        video = message.video
        post_handler_data.post_images.insert(0, ArtworkImage(art_id=114514, file_name=video.file_id))
        await message.reply_text("插入视频成功")
        await message.reply_text("请选择你的操作", reply_markup=self.MENU_KEYBOARD)
        return CHECK_COMMAND

    @conversation.state(state=SEND_POST)
    @handler.message(filters=filters.TEXT & ~filters.COMMAND, block=False)
    async def send_post(self, update: "Update", context: "ContextTypes.DEFAULT_TYPE") -> int:
        post_handler_data: PostHandlerData = context.chat_data.get("post_handler_data")
        message = update.effective_message
        if message.text == "退出":
            await message.reply_text(text="退出任务", reply_markup=ReplyKeyboardRemove())
            return ConversationHandler.END
        await message.reply_text("正在推送", reply_markup=ReplyKeyboardRemove())
        channel_id = post_handler_data.channel_id
        channel_name = None
        try:
            for channel_info in config.channels:
                if post_handler_data.channel_id == channel_info:
                    channel_name = await self.get_chat_username(chat_id=channel_id)
        except KeyError as exc:
            logger.error("从配置文件获取频道信息发生错误，退出任务")
            logger.exception(exc)
            await message.reply_text("从配置文件获取频道信息发生错误，退出任务", reply_markup=ReplyKeyboardRemove())
            return ConversationHandler.END
        post_text = post_handler_data.post_text
        post_images = []
        for index, _ in enumerate(post_handler_data.post_images):
            if index + 1 not in post_handler_data.delete_photo:
                post_images.append(post_handler_data.post_images[index])
        post_text += f" @{escape_markdown(channel_name, version=2)}"
        for tag in post_handler_data.tags:
            post_text += f" \\#{tag}"
        try:
            if len(post_images) > 1:
                media = [self.input_media(img_info) for img_info in post_images if not img_info.is_error]
                index = (math.ceil(len(media) / 10) - 1) * 10
                media[index].caption = post_text
                media[index].parse_mode = ParseMode.MARKDOWN_V2
                for group in ArkoWrapper(media).group(10):  # 每 10 张图片分一个组
                    await context.bot.send_media_group(channel_id, media=list(group), write_timeout=len(group) * 5)
            elif len(post_images) == 1:
                image = post_images[0]
                if image.is_video:
                    await context.bot.send_video(
                        channel_id, image.data, caption=post_text, parse_mode=ParseMode.MARKDOWN_V2
                    )
                elif image.is_gif:
                    await context.bot.send_animation(
                        channel_id, image.data, caption=post_text, parse_mode=ParseMode.MARKDOWN_V2
                    )
                else:
                    await context.bot.send_photo(
                        channel_id, image.data, caption=post_text, parse_mode=ParseMode.MARKDOWN_V2
                    )
            elif not post_images:
                await context.bot.send_message(channel_id, post_text, parse_mode=ParseMode.MARKDOWN_V2)
            else:
                await message.reply_text("图片获取错误", reply_markup=ReplyKeyboardRemove())  # excuse?
                return ConversationHandler.END
        except BadRequest as exc:
            await message.reply_text(f"发送图片时发生错误 {exc.message}", reply_markup=ReplyKeyboardRemove())
            logger.error("Post模块发送图片时发生错误 %s", exc.message)
            return ConversationHandler.END
        except TypeError as exc:
            await message.reply_text("发送图片时发生错误，错误信息已经写到日记", reply_markup=ReplyKeyboardRemove())
            logger.error("Post模块发送图片时发生错误", exc_info=exc)
        await message.reply_text("推送成功", reply_markup=ReplyKeyboardRemove())
        return ConversationHandler.END
